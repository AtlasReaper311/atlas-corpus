"""Public corpus source policy and provenance helpers.

The public/private boundary is strongest when it is enforced before
chunking and embedding. This module turns the Atlas public
classification projection into an allowlist and provides small helpers
for the metadata that search and citations carry downstream.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote


CLASSIFICATION_AUTHORITY = (
    "AtlasReaper311/atlas-infra/policy/public-repository-classifications.json"
)

# Public anchors that every successful refresh must include. CURATED_DOCS
# may add files. It cannot drop these. docker-compose.yml and .env.example
# must carry the same pairs; a shorter env list used to omit
# atlas-public-corpus-operations.md even when the mount was present.
CANONICAL_CURATED_DOCS: tuple[tuple[str, str], ...] = (
    ("ramone-public-context.md", "ramone-public"),
    ("ramone-public-faq.md", "ramone-public"),
    ("atlas-public-boundaries.md", "policy"),
    ("atlas-public-context.md", "portfolio"),
    ("atlas-public-service-map.md", "portfolio"),
    ("atlas-public-retrieval-map.md", "policy"),
    ("atlas-public-corpus-operations.md", "policy"),
    ("atlas-brand.md", "brand"),
    ("specular-core-public-profile.md", "infra-public"),
    ("atlas-public-estate-map.md", "estate-map"),
    ("atlas-public-runtime-catalog.md", "runtime-catalog"),
    ("atlas-public-ramone-architecture.md", "ramone-public"),
    ("atlas-public-history.md", "public-history"),
)


class CuratedDocsError(RuntimeError):
    """A listed public anchor is missing or malformed.

    The refresh must fail before it writes the index. Skipping the file
    used to leave a successful index made only of READMEs, ADRs, and
    site pages.
    """


@dataclass(frozen=True)
class RepoPolicy:
    """One repository entry from the public classification projection."""

    name: str
    full_name: str
    scope: str
    lifecycle: str
    provenance: str
    runtime_service: bool


@dataclass(frozen=True)
class SourceDocument:
    """One approved document ready for chunking."""

    repo: str
    path: str
    doc_type: str
    text: str
    metadata: dict = field(default_factory=dict)


def parse_public_classification(text: str) -> dict[str, RepoPolicy]:
    """Parse the Atlas public classification projection into a repo map."""
    payload = json.loads(text)
    repos: dict[str, RepoPolicy] = {}
    for entry in payload.get("repositories", []):
        full_name = str(entry.get("repository", ""))
        if "/" not in full_name:
            continue
        name = full_name.rsplit("/", 1)[1]
        repos[name] = RepoPolicy(
            name=name,
            full_name=full_name,
            scope=str(entry.get("scope", "")),
            lifecycle=str(entry.get("lifecycle", "")),
            provenance=str(entry.get("provenance", "")),
            runtime_service=bool(entry.get("runtime_service", False)),
        )
    return repos


def content_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def github_blob_url(owner: str, repo: str, path: str, ref: str = "main") -> str:
    quoted_path = "/".join(quote(part) for part in path.replace("\\", "/").split("/"))
    return f"https://github.com/{owner}/{repo}/blob/{quote(ref, safe='')}/{quoted_path}"


def site_public_url(path: str) -> str:
    clean = path.replace("\\", "/")
    if clean.endswith("/index.html"):
        clean = clean[: -len("index.html")]
    elif clean.endswith(".html"):
        clean = clean[: -len(".html")] + "/"
    return "https://atlas-systems.uk/" + clean.lstrip("/")


def source_title(repo: str, path: str, heading: str | None = None) -> str:
    base = f"{repo}/{path}"
    return f"{base} > {heading}" if heading else base


def source_id(repo: str, path: str, chunk_index: int) -> str:
    return f"{repo}/{path}#{chunk_index}"


def repo_metadata(policy: RepoPolicy | None) -> dict:
    """Metadata common to every public-classified repo document."""
    if policy is None:
        return {
            "source_class": "public-classified",
            "source_scope": "public",
            "source_lifecycle": "",
            "source_provenance": "",
            "runtime_service": False,
            "source_authority": CLASSIFICATION_AUTHORITY,
        }
    return {
        "source_class": "public-classified",
        "source_scope": policy.scope,
        "source_lifecycle": policy.lifecycle,
        "source_provenance": policy.provenance,
        "runtime_service": policy.runtime_service,
        "source_authority": CLASSIFICATION_AUTHORITY,
    }


def format_curated_docs(entries: tuple[tuple[str, str], ...] | list[tuple[str, str]]) -> str:
    """Serialize filename:doc_type pairs the way CURATED_DOCS expects them."""
    return ",".join(f"{filename}:{doc_type}" for filename, doc_type in entries)


def _curated_filename(filename: str) -> str:
    """Reject path separators so a CURATED_DOCS entry cannot escape docs/."""
    cleaned = filename.strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or cleaned.startswith(".")
    ):
        raise CuratedDocsError(
            "curated doc filename must be a single docs/ file name, "
            f"got {filename!r}"
        )
    return cleaned


def parse_curated_docs(value: str) -> list[tuple[str, str]]:
    """Parse a CURATED_DOCS string into filename, doc_type pairs."""
    entries: list[tuple[str, str]] = []
    for raw in value.split(","):
        entry = raw.strip()
        if not entry:
            continue
        if ":" not in entry:
            raise CuratedDocsError(
                f"curated doc entry must be filename:doc_type, got {entry!r}"
            )
        filename, doc_type = entry.split(":", 1)
        doc_type = doc_type.strip()
        if not doc_type or any(char in doc_type for char in "/\\\n\r"):
            raise CuratedDocsError(
                f"curated doc type is invalid for {filename.strip()!r}"
            )
        entries.append((_curated_filename(filename), doc_type))
    return entries


def required_curated_docs(configured: str) -> list[tuple[str, str]]:
    """Canonical public anchors, plus any extra CURATED_DOCS entries.

    An empty or shorter environment value cannot remove the canonical
    set. Repeating a canonical filename keeps the canonical doc type.
    """
    ordered = list(CANONICAL_CURATED_DOCS)
    seen = {filename for filename, _doc_type in ordered}
    for filename, doc_type in parse_curated_docs(configured):
        if filename not in seen:
            ordered.append((filename, doc_type))
            seen.add(filename)
    return ordered


def read_curated_doc(docs_dir: str, filename: str) -> str | None:
    """Read one mounted curated public doc without following path escapes."""
    try:
        safe_name = _curated_filename(filename)
    except CuratedDocsError:
        return None
    root = Path(docs_dir).resolve()
    target = (root / safe_name).resolve()
    if root not in target.parents or not target.is_file():
        return None
    return target.read_text(encoding="utf-8", errors="replace")


def ingest_timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
