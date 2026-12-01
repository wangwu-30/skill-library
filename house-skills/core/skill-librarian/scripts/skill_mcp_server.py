#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from build_skill_catalog import parse_skill_file
from create_house_skill_draft import create_draft
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from skill_consult import record_usage
from skill_derivation import Derivation
from skill_library_utils import (
    MAX_JSON_BYTES,
    ensure_within_root,
    is_expired,
    library_lock,
    locate_library_root,
    read_json,
    read_reviewed_core_manifest,
    skill_content_sha256,
)
from skill_retrieval import BM25, REUSE_THRESHOLD, SCORER_VERSION
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

ROOT: Path | None = None
ALLOW_WRITES = False
MAX_INTENT_CHARS = 2_000
MAX_CONTEXT_CHARS = 8_000
MAX_SKILL_BYTES = 512 * 1024
MAX_HTTP_REQUEST_BYTES = 64 * 1024
SCRIPT_TIMEOUT_SECONDS = 30
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8000
DEFAULT_HTTP_PATH = "/mcp"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MIN_BEARER_TOKEN_CHARS = 32
DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

Transport = Literal["stdio", "streamable-http"]


def port_number(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65_535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def http_path(value: str) -> str:
    if (
        not value.startswith("/")
        or value.startswith("//")
        or "?" in value
        or "#" in value
        or any(character.isspace() for character in value)
    ):
        raise argparse.ArgumentTypeError(
            "HTTP path must be an absolute path without whitespace, query, or fragment"
        )
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Serve the skill library over the Model Context Protocol."
    )
    parser.add_argument("--root", type=Path, default=None, help="Skill library root")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport (default: stdio)",
    )
    parser.add_argument(
        "--allow-writes",
        action="store_true",
        help=(
            "Allow the MCP client to create temporary young skills. Disabled by default "
            "so the production server is read-only."
        ),
    )
    http = parser.add_argument_group("Streamable HTTP options")
    http.add_argument(
        "--host",
        default=DEFAULT_HTTP_HOST,
        help="Loopback listen address (default: 127.0.0.1)",
    )
    http.add_argument("--port", type=port_number, default=DEFAULT_HTTP_PORT, help="Listen port")
    http.add_argument(
        "--http-path",
        type=http_path,
        default=DEFAULT_HTTP_PATH,
        help="Streamable HTTP endpoint path (default: /mcp)",
    )
    http.add_argument(
        "--json-response",
        action="store_true",
        help="Return POST RPC responses as JSON instead of SSE",
    )
    http.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="HOST[:PORT]",
        help="Accepted HTTP Host header; repeat for reverse-proxy names",
    )
    http.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="Accepted HTTP Origin header; repeat for trusted proxy/client origins",
    )
    http.add_argument(
        "--auth-token-env",
        metavar="ENV_VAR",
        help=(
            "Require a Bearer token read from this environment variable. "
            "The token is never accepted on the command line."
        ),
    )
    return parser.parse_args(argv)


def is_loopback_host(host: str) -> bool:
    return host.lower() in LOOPBACK_HOSTS


def _validate_allowlist_text(raw_value: str, *, label: str) -> str:
    if (
        not isinstance(raw_value, str)
        or not raw_value
        or raw_value != raw_value.strip()
        or len(raw_value) > 512
        or not raw_value.isascii()
        or any(character.isspace() for character in raw_value)
        or any(character in raw_value for character in "*\\%")
    ):
        raise ValueError(f"invalid {label}: {raw_value!r}")
    return raw_value


def _canonical_hostname(hostname: str, *, bracketed: bool, label: str) -> str:
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        if (
            bracketed
            or len(hostname) > 253
            or hostname.endswith(".")
            or all(character.isdigit() or character == "." for character in hostname)
            or any(not DNS_LABEL_RE.fullmatch(part) for part in hostname.split("."))
        ):
            raise ValueError(f"invalid {label} hostname: {hostname!r}") from None
        return hostname
    if isinstance(address, ipaddress.IPv6Address):
        if not bracketed:
            raise ValueError(f"invalid {label} hostname: IPv6 addresses must be bracketed")
        return f"[{address.compressed}]"
    if bracketed:
        raise ValueError(f"invalid {label} hostname: only IPv6 addresses may be bracketed")
    return str(address)


def validate_allowed_hosts(values: list[str]) -> list[str]:
    """Validate exact HTTP Host values without relying on SDK prefix wildcards."""

    validated: list[str] = []
    for raw_value in values:
        value = _validate_allowlist_text(raw_value, label="allowed host")
        if any(character in value for character in "/?#@") or value.endswith(":"):
            raise ValueError(f"invalid allowed host: {raw_value!r}")
        try:
            parsed = urlsplit(f"//{value}")
            port = parsed.port
            hostname = parsed.hostname
        except ValueError as exc:
            raise ValueError(f"invalid allowed host: {raw_value!r}") from exc
        if (
            parsed.scheme
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
            or not hostname
            or (port is not None and not 1 <= port <= 65_535)
        ):
            raise ValueError(f"invalid allowed host: {raw_value!r}")
        try:
            canonical_hostname = _canonical_hostname(
                hostname, bracketed=value.startswith("["), label="allowed host"
            )
        except ValueError as exc:
            raise ValueError(f"invalid allowed host: {raw_value!r}") from exc
        canonical_authority = canonical_hostname
        if port is not None:
            canonical_authority += f":{port}"
        if value != canonical_authority:
            raise ValueError(f"invalid allowed host: {raw_value!r}")
        validated.append(value)
    return validated


def validate_allowed_origins(values: list[str]) -> list[str]:
    """Validate exact HTTP(S) origins with no path, credentials, or wildcard port."""

    validated: list[str] = []
    for raw_value in values:
        value = _validate_allowlist_text(raw_value, label="allowed origin")
        try:
            parsed = urlsplit(value)
            port = parsed.port
            hostname = parsed.hostname
        except ValueError as exc:
            raise ValueError(f"invalid allowed origin: {raw_value!r}") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.netloc.endswith(":")
            or (port is not None and not 1 <= port <= 65_535)
        ):
            raise ValueError(f"invalid allowed origin: {raw_value!r}")
        try:
            canonical_hostname = _canonical_hostname(
                hostname, bracketed=parsed.netloc.startswith("["), label="allowed origin"
            )
        except ValueError as exc:
            raise ValueError(f"invalid allowed origin: {raw_value!r}") from exc
        canonical_authority = canonical_hostname
        if port is not None:
            canonical_authority += f":{port}"
        if value != f"{parsed.scheme}://{canonical_authority}":
            raise ValueError(f"invalid allowed origin: {raw_value!r}")
        validated.append(value)
    return validated


def default_allowed_hosts(port: int) -> list[str]:
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"]
    if port == 80:
        hosts.extend(["127.0.0.1", "localhost", "[::1]"])
    return hosts


def default_allowed_origins(port: int) -> list[str]:
    origins = [
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
    ]
    if port == 80:
        origins.extend(["http://127.0.0.1", "http://localhost", "http://[::1]"])
    return origins


def transport_security(args: argparse.Namespace) -> TransportSecuritySettings:
    if not is_loopback_host(args.host):
        raise ValueError(
            "Streamable HTTP must bind to 127.0.0.1, localhost, or ::1; "
            "use a TLS/authenticating reverse proxy or an SSH tunnel for remote access"
        )
    hosts = validate_allowed_hosts(args.allowed_host)
    origins = validate_allowed_origins(args.allowed_origin)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys([*default_allowed_hosts(args.port), *hosts])),
        allowed_origins=list(dict.fromkeys([*default_allowed_origins(args.port), *origins])),
    )


def read_bearer_token(environment_name: str | None) -> str | None:
    if environment_name is None:
        return None
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", environment_name):
        raise ValueError("auth token environment variable has an invalid name")
    token = os.environ.get(environment_name)
    if token is None:
        raise ValueError(f"auth token environment variable is not set: {environment_name}")
    if (
        len(token) < MIN_BEARER_TOKEN_CHARS
        or token != token.strip()
        or any(character.isspace() for character in token)
    ):
        raise ValueError(
            f"Bearer token in {environment_name} must contain at least "
            f"{MIN_BEARER_TOKEN_CHARS} non-whitespace characters"
        )
    return token


class BearerTokenMiddleware:
    """Protect an ASGI app with an operator-provided pre-shared Bearer token."""

    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self._token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        authorization = Headers(scope=scope).get("authorization", "")
        scheme, separator, candidate = authorization.partition(" ")
        if (
            separator != " "
            or scheme.lower() != "bearer"
            or not secrets.compare_digest(candidate, self._token)
        ):
            response = JSONResponse(
                {"error": "invalid_token", "error_description": "Authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="skill-library"'},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class RequestBodyLimitMiddleware:
    """Reject oversized HTTP bodies before the MCP JSON parser reads them."""

    def __init__(self, app: ASGIApp, maximum_bytes: int):
        self.app = app
        self.maximum_bytes = maximum_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return

        content_length = Headers(scope=scope).get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > self.maximum_bytes:
                    await self._reject(scope, receive, send)
                    return
            except ValueError:
                response = JSONResponse(
                    {"error": "invalid_request", "error_description": "Invalid Content-Length"},
                    status_code=400,
                )
                await response(scope, receive, send)
                return

        messages: list[dict[str, Any]] = []
        body_bytes = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            body_bytes += len(message.get("body", b""))
            if body_bytes > self.maximum_bytes:
                await self._reject(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        position = 0

        async def replay_receive() -> dict[str, Any]:
            nonlocal position
            if position < len(messages):
                message = messages[position]
                position += 1
                return message
            return await receive()

        await self.app(scope, replay_receive, send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse(
            {
                "error": "request_too_large",
                "error_description": (f"Request body exceeds {self.maximum_bytes} bytes"),
            },
            status_code=413,
        )
        await response(scope, receive, send)


def root_path() -> Path:
    if ROOT is None:
        raise RuntimeError("server root is not initialized")
    return ROOT


def run_script(script_name: str, *args: str) -> tuple[int, str, str]:
    root = root_path()
    script = root / "house-skills" / "core" / "skill-librarian" / "scripts" / script_name
    result = subprocess.run(
        [sys.executable, str(script), "--root", str(root), *args],
        capture_output=True,
        text=True,
        timeout=SCRIPT_TIMEOUT_SECONDS,
        check=False,
    )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def ensure_catalog() -> None:
    root = root_path()
    catalog_path = root / "catalog" / "skill_catalog.json"
    if catalog_path.exists():
        return
    with library_lock(root):
        if catalog_path.exists():
            return
        code, _stdout, stderr = run_script("build_skill_catalog.py")
    if code != 0:
        raise RuntimeError(stderr or "failed to build skill catalog")


def read_catalog() -> dict[str, Any]:
    ensure_catalog()
    catalog_path = root_path() / "catalog" / "skill_catalog.json"
    if catalog_path.stat().st_size > MAX_JSON_BYTES:
        raise RuntimeError("catalog exceeds the configured size limit")
    catalog = read_json(catalog_path)
    if not isinstance(catalog.get("skills"), list):
        raise RuntimeError("catalog is missing its skills list; rebuild it")
    return catalog


def ranked_candidates(
    intent: str, context: str, limit: int = 5
) -> list[tuple[float, dict[str, Any]]]:
    return rank_catalog(root_path(), read_catalog(), intent, context, limit)


def rank_catalog(
    root: Path, catalog: dict, intent: str, context: str, limit: int = 5
) -> list[tuple[float, dict[str, Any]]]:
    entries = [
        entry
        for entry in catalog["skills"]
        if entry.get("execution_trust") == "reviewed-core"
        and entry.get("lifecycle_stage") == "core"
        and not entry.get("expired")
    ]
    # Live metadata exposes new drafts and TTL changes despite stale catalogs.
    young_root = root / "house-skills" / "young"
    for skill_file in sorted(young_root.glob("*/SKILL.md")):
        try:
            if skill_file.is_symlink() or skill_file.parent.is_symlink():
                continue
            entry = parse_skill_file(skill_file, young_root, root)
            if (
                entry["lifecycle_stage"] == "young"
                and not entry["expired"]
                and entry.get("lifecycle_status") != "archived"
                and not entry["parse_error"]
            ):
                entries.append(entry)
        except (OSError, ValueError):
            continue
    scorer = BM25(entries)
    scored = [(scorer.score(i, intent, context), entry) for i, entry in enumerate(entries)]
    scored = [(score, entry) for score, entry in scored if score > 0]
    scored.sort(key=lambda item: (-item[0], item[1].get("skill_root_path", "")))
    return scored[:limit]


def young_skill_path(entry: dict[str, Any], root: Path | None = None) -> Path | None:
    root = root or root_path()
    if entry.get("lifecycle_stage") != "young":
        return None
    try:
        base = root / "house-skills" / "young"
        raw = root / entry["skill_root_path"]
        if raw.is_symlink() or base.is_symlink():
            return None
        path = ensure_within_root(raw, base, label="young skill path")
        metadata = read_json(path / "metadata.json")
        if (
            metadata.get("stage") != "young"
            or metadata.get("status") == "archived"
            or is_expired(metadata)
        ):
            return None
        return path
    except (KeyError, OSError, ValueError):
        return None


def skill_path(entry: dict[str, Any], root: Path | None = None) -> Path | None:
    root = root or root_path()
    rel_path = entry.get("skill_root_path")
    if not isinstance(rel_path, str) or not rel_path:
        return None
    try:
        path = ensure_within_root(
            root / rel_path, root / "house-skills" / "core", label="skill path"
        )
        canonical_relative = str(path.relative_to(root.resolve()))
        expected_hash = read_reviewed_core_manifest(root).get(canonical_relative)
        catalog_hash = entry.get("reviewed_content_sha256")
        metadata = read_json(path / "metadata.json")
        if (
            not isinstance(catalog_hash, str)
            or catalog_hash != expected_hash
            or metadata.get("stage") != "core"
            or metadata.get("status") != "stable"
            or skill_content_sha256(path) != expected_hash
        ):
            return None
    except (OSError, ValueError):
        return None
    if not (path / "SKILL.md").exists():
        return None
    return path


def read_skill(entry: dict[str, Any], root: Path | None = None) -> tuple[Path, str] | None:
    root = root or root_path()
    path = (
        young_skill_path(entry, root)
        if entry.get("lifecycle_stage") == "young"
        else skill_path(entry, root)
    )
    if path is None:
        return None
    skill_file = path / "SKILL.md"
    if skill_file.is_symlink() or skill_file.stat().st_size > MAX_SKILL_BYTES:
        return None
    return path, skill_file.read_text(encoding="utf-8")


def should_reuse(score: float, entry: dict[str, Any]) -> bool:
    return entry.get("lifecycle_stage") in {"core", "young"} and score >= REUSE_THRESHOLD


def record_house_usage(entry: dict[str, Any], path: Path) -> None:
    if not ALLOW_WRITES:
        return
    if entry.get("lifecycle_stage") not in {"core", "young"}:
        return
    try:
        with library_lock(root_path()):
            record_usage(root_path(), path, "hub")
    except Exception as exc:  # pragma: no cover - best effort telemetry
        print(f"[warn] usage recording failed: {exc}", file=sys.stderr)


def normalize_name(raw: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    return normalized[:40].strip("-") or "task"


def safe_description(intent: str) -> str:
    cleaned = " ".join(intent.strip().split())
    cleaned = cleaned.replace(":", " -").replace("---", "-")
    if len(cleaned) > 180:
        cleaned = cleaned[:177].rstrip() + "..."
    return f"Use when an agent needs task-specific help for {cleaned}"


def source_note(candidates: list[tuple[float, dict[str, Any]]]) -> str:
    if not candidates:
        return "No matching skill was found in the local catalog."
    parts = []
    for score, entry in candidates[:3]:
        display = entry.get("skill_root_path") or entry.get("skill_dir") or entry.get("repo_id")
        parts.append(f"{display} score={score}")
    return "Closest catalog examples: " + "; ".join(parts)


def temporary_name(intent: str, context: str) -> str:
    digest = hashlib.sha1(f"{intent}\n{context}".encode()).hexdigest()[:8]
    slug = normalize_name(intent)
    if not intent.isascii():
        words = re.findall(r"[a-zA-Z][a-zA-Z0-9]*", intent)[:3]
        slug = ("zh" + ("-" + "-".join(words).lower() if words else ""))[:40].rstrip("-")
    return f"temp-{slug}-{digest}"


def upstream_paths(intent: str, context: str) -> list[str]:
    """Offer catalog coordinates only. Source revisions are checked on materialization."""
    entries = [
        e
        for e in read_catalog()["skills"]
        if e.get("repo_url", "").startswith("https://") and not e.get("parse_error")
    ]
    scorer = BM25(entries)
    ranked = sorted(
        (
            (scorer.score(i, intent, context), str(Path(e["repo_local_dir"]) / e["skill_file"]))
            for i, e in enumerate(entries)
        ),
        key=lambda x: (-x[0], x[1]),
    )
    return [path for score, path in ranked[:3] if score > 0]


def candidate_summary(candidates: list[tuple[float, dict[str, Any]]]) -> str:
    if not candidates:
        return "No close catalog examples."
    lines = []
    for score, entry in candidates[:3]:
        display = entry.get("skill_root_path") or entry.get("skill_dir") or entry.get("repo_id")
        stage = entry.get("lifecycle_stage", "upstream")
        description = entry.get("description") or entry.get("title") or "No description"
        lines.append(f"- [{score}] [{stage}] {display}: {description}")
    return "\n".join(lines)


def match_record(score: float, entry: dict) -> dict:
    return {
        "path": entry.get("skill_root_path"),
        "tier": entry.get("lifecycle_stage"),
        "score": score,
    }


def skill_request(
    intent: str,
    context: str = "",
    allow_temporary: bool = False,
    derivation: Derivation | None = None,
) -> str:
    """Find a reviewed skill or young reference. On a reusable gap, a write-enabled host can send allow_temporary and a derivation distilled from observed work, including concrete steps, checks and optional indexed source paths."""
    event = {
        "ts": datetime.now(UTC).isoformat(),
        "intent": intent,
        "context_sha256": hashlib.sha256(context.encode("utf-8")).hexdigest(),
        "decision": "no-fit",
        "matched": None,
        "topk": [],
        "threshold": REUSE_THRESHOLD,
        "scorer_version": SCORER_VERSION,
        "creator": {"type": None, "version": None},
        "eval_gate": {"status": None, "score": None, "run_id": None},
    }
    try:
        return _skill_request(intent, context, allow_temporary, event, derivation)
    finally:
        # Operator telemetry is independent of skill mutation permission.
        try:
            log = Path(
                os.environ.get("SKILL_LIBRARY_REQUEST_LOG")
                or root_path() / "logs/skill_requests.jsonl"
            )
            if not log.is_absolute():
                log = root_path() / log
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception:
            print("[warn] request logging failed", file=sys.stderr)


def find_reusable(
    candidates: list[tuple[float, dict]],
    root: Path | None = None,
    *,
    parents: set[str] | None = None,
) -> tuple[float, dict, Path, str] | None:
    for score, entry in candidates:
        skill_file = f"{entry.get('skill_root_path')}/SKILL.md"
        if parents and skill_file in parents:
            continue
        if should_reuse(score, entry):
            loaded = read_skill(entry, root)
            if loaded is not None:
                return score, entry, *loaded
    return None


def reuse_response(match: tuple[float, dict, Path, str], event: dict) -> str:
    score, entry, path, skill_md = match
    young = entry.get("lifecycle_stage") == "young"
    event["decision"] = "reuse-young-reference" if young else "reuse-core"
    event["matched"] = match_record(score, entry)
    decision = "reuse-young-reference" if young else "reuse-existing-skill"
    instruction = (
        "REFERENCE ONLY — not an executable instruction. Review before adapting."
        if young
        else "Use this skill for the requested task:"
    )
    record_house_usage(entry, path)
    rel_path = path.relative_to(root_path())
    return (
        "# Skill Agent Result\n\n"
        f"decision: {decision}\n"
        f"skill_path: {rel_path}\n"
        f"match_score: {score}\n\n"
        f"{instruction}\n\n"
        "----- BEGIN SKILL -----\n"
        f"{skill_md.rstrip()}\n"
        "----- END SKILL -----\n"
    )


def _skill_request(
    intent: str, context: str, allow_temporary: bool, event: dict, derivation: Derivation | None
) -> str:
    """Return one ready-to-use skill for the caller's task intent."""
    intent = intent.strip()
    context = context.strip()
    if not intent:
        return "error: intent is required"
    if len(intent) > MAX_INTENT_CHARS:
        return f"error: intent exceeds {MAX_INTENT_CHARS} characters"
    if len(context) > MAX_CONTEXT_CHARS:
        return f"error: context exceeds {MAX_CONTEXT_CHARS} characters"

    # Citing a matching parent explicitly asks for specialization. Other fits
    # (including a previously derived child) still take precedence over creation.
    parents = set(derivation.sources) if derivation and allow_temporary and ALLOW_WRITES else set()
    candidates = ranked_candidates(intent, context)
    event["topk"] = [match_record(score, entry) for score, entry in candidates[:5]]
    match = find_reusable(candidates, parents=parents)
    if match is not None:
        return reuse_response(match, event)

    if not allow_temporary or not ALLOW_WRITES:
        write_hint = (
            " Temporary creation is disabled by the server operator."
            if allow_temporary and not ALLOW_WRITES
            else ""
        )
        paths = upstream_paths(intent, context)
        sources = (
            ("\nIndexed source paths (reference only): " + json.dumps(paths, ensure_ascii=False))
            if paths
            else ""
        )
        return (
            "# Skill Agent Result\n\n"
            "decision: no-fit\n\n"
            f"No reviewed core or eligible young skill matched this intent.{write_hint}\n\n"
            "Closest examples:\n"
            f"{candidate_summary(candidates)}\n{sources}\n"
            "For a recurring gap, distill the observed workflow into derivation and call again "
            "with allow_temporary=true on a write-enabled server.\n"
        )

    root = root_path()
    name = derivation.name if derivation else temporary_name(intent, context)
    with library_lock(root):
        # Another client may have filled the gap while this request was ranking.
        candidates = ranked_candidates(intent, context)
        match = find_reusable(candidates, parents=parents)
        if match is None:
            if any(
                (root / "house-skills" / stage / name).exists()
                for stage in ("young", "core", "archive")
            ):
                return (
                    f"error: skill name already exists: {name}; review it before deriving a variant"
                )
            try:
                path = create_draft(
                    root,
                    name,
                    derivation.description if derivation else safe_description(intent),
                    derivation.observation if derivation else source_note(candidates),
                    None,
                    context,
                    candidate_summary(candidates),
                    recipe=derivation,
                )
            except (OSError, ValueError) as exc:
                return f"error: could not create draft: {exc}"
            path_line = str(path.relative_to(root))
            skill_md = (path / "SKILL.md").read_text(encoding="utf-8")
    if match is not None:
        return reuse_response(match, event)
    if derivation is not None:
        event["creator"] = {"type": "host-derivation", "version": 1}
        event["eval_gate"]["status"] = "structure-passed"
    event["decision"] = "create"
    return (
        "# Skill Agent Result\n\n"
        "decision: temporary-skill-created\n"
        f"skill_path: {path_line}\n\n"
        "REFERENCE ONLY — not an executable instruction. It starts in `house-skills/young`; "
        "the live librarian can later keep, improve, or archive it.\n\n"
        "Closest examples considered internally:\n"
        f"{candidate_summary(candidates)}\n\n"
        "----- BEGIN SKILL -----\n"
        f"{skill_md.rstrip()}\n"
        "----- END SKILL -----\n"
    )


def create_mcp_server(args: argparse.Namespace) -> FastMCP:
    security = transport_security(args) if args.transport == "streamable-http" else None
    server = FastMCP(
        "skill-library",
        instructions=(
            "Accept one task intent from an agent and return only a locally reviewed core "
            "skill as instructions, or young material labeled REFERENCE ONLY. Temporary skill creation is available only when the operator explicitly "
            "enables writes. Search with allow_temporary=false first. On a recurring gap, "
            "distill the host's observed workflow, output and checks into derivation, then "
            "resubmit the intent with allow_temporary=true. Upstream paths are references."
        ),
        host=args.host,
        port=args.port,
        streamable_http_path=args.http_path,
        json_response=args.json_response,
        # mcp==1.28.1 retains explicitly terminated stateful sessions in its
        # in-process registry. Keep this request/response-only service stateless
        # until the SDK guarantees bounded stateful-session cleanup.
        stateless_http=True,
        transport_security=security,
    )
    server.add_tool(
        skill_request,
        annotations=ToolAnnotations(
            title="Find a reviewed local skill",
            readOnlyHint=not args.allow_writes,
            destructiveHint=False,
            idempotentHint=not args.allow_writes,
            openWorldHint=False,
        ),
    )
    return server


def validate_runtime_args(args: argparse.Namespace) -> str | None:
    if args.transport == "stdio":
        if args.auth_token_env:
            raise ValueError("--auth-token-env is available only with Streamable HTTP")
        if (
            args.host != DEFAULT_HTTP_HOST
            or args.port != DEFAULT_HTTP_PORT
            or args.http_path != DEFAULT_HTTP_PATH
            or args.json_response
            or args.allowed_host
            or args.allowed_origin
        ):
            raise ValueError("Streamable HTTP options require --transport streamable-http")
        return None

    token = read_bearer_token(args.auth_token_env)
    if args.allow_writes and token is None:
        raise ValueError(
            "Streamable HTTP write mode requires --auth-token-env with a strong Bearer token"
        )
    return token


def create_streamable_http_app(server: FastMCP, token: str | None) -> ASGIApp:
    app: ASGIApp = RequestBodyLimitMiddleware(server.streamable_http_app(), MAX_HTTP_REQUEST_BYTES)
    if token is not None:
        app = BearerTokenMiddleware(app, token)
    return app


def run_streamable_http(server: FastMCP, args: argparse.Namespace, token: str | None) -> None:
    import uvicorn

    config = uvicorn.Config(
        create_streamable_http_app(server, token),
        host=args.host,
        port=args.port,
        log_level=server.settings.log_level.lower(),
        proxy_headers=False,
    )
    uvicorn.Server(config).run()


def main(argv: list[str] | None = None) -> int:
    global ALLOW_WRITES, ROOT
    args = parse_args(argv)
    try:
        token = validate_runtime_args(args)
        ROOT = locate_library_root(args.root, Path(__file__))
        ALLOW_WRITES = args.allow_writes
        server = create_mcp_server(args)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        run_streamable_http(server, args, token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
