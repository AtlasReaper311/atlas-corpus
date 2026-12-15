"""Curated public anchors are part of every successful refresh."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.config import Settings
from app.ingester import GitHubFile, _load_curated_documents, run_ingest
from app.source_policy import (
    CANONICAL_CURATED_DOCS,
    CuratedDocsError,
    format_curated_docs,
    read_curated_doc,
    required_curated_docs,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "golden_questions.json"


def _settings(**overrides) -> Settings:
    values = {
        "curated_docs": "",
        "docs_dir": "/no/such/curated-docs",
        "extra_files": "",
        "case_study_prefix": "never/",
        "article_prefix": "never/",
    }
    values.update(overrides)
    return Settings(**values)


class _GitHub:
    def __init__(self, files: dict[str, str] | None = None, missing: set[str] | None = None):
        self.files = files or {}
        self.missing = missing or set()
        self.requested: list[str] = []

    async def get_file_info(self, owner, repo, path):
        self.requested.append(f"{repo}:{path}")
        if path in self.missing:
            return None
        if path in self.files:
            return SimpleNamespace(
                text=self.files[path],
                sha=f"sha-{path}",
                html_url=f"https://example.test/{path}",
                download_url="",
            )
        if path.startswith("docs/") and path.endswith(".md"):
            return SimpleNamespace(
                text=f"# {path}\npublic anchor",
                sha=f"sha-{path}",
                html_url=f"https://example.test/{path}",
                download_url="",
            )
        return None


class CuratedDocPolicyTests(unittest.TestCase):
    def test_canonical_set_includes_the_public_anchors_golden_questions_expect(self):
        names = {filename for filename, _doc_type in CANONICAL_CURATED_DOCS}
        self.assertIn("specular-core-public-profile.md", names)
        self.assertIn("ramone-public-faq.md", names)
        self.assertIn("atlas-public-service-map.md", names)
        self.assertIn("atlas-public-corpus-operations.md", names)
        self.assertNotIn("atlas-cv-private-boundary.md", names)
        self.assertNotIn("Atlas_Systems_-context.md", names)

        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for case in payload["cases"]:
            for path in case["expected_source_files"]:
                if path.startswith("docs/") and path.endswith(".md"):
                    self.assertIn(Path(path).name, names)

    def test_short_or_empty_config_cannot_drop_the_canonical_set(self):
        self.assertEqual(
            [filename for filename, _doc_type in CANONICAL_CURATED_DOCS],
            [filename for filename, _doc_type in required_curated_docs("")],
        )
        short = required_curated_docs("ramone-public-faq.md:other,extra-public.md:notes")
        by_name = dict(short)
        self.assertEqual("ramone-public", by_name["ramone-public-faq.md"])
        self.assertEqual("infra-public", by_name["specular-core-public-profile.md"])
        self.assertEqual("notes", by_name["extra-public.md"])

    def test_curated_entry_cannot_escape_the_docs_directory(self):
        with self.assertRaises(CuratedDocsError):
            required_curated_docs("../atlas-cv-private-boundary.md:policy")
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(read_curated_doc(tmp, "../atlas-cv-private-boundary.md"))
            self.assertIsNone(read_curated_doc(tmp, "atlas-cv-private-boundary.md"))

    def test_defaults_match_across_config_compose_and_env_example(self):
        expected = format_curated_docs(CANONICAL_CURATED_DOCS)
        self.assertEqual(expected, Settings.model_fields["curated_docs"].default)
        self.assertIn("atlas-public-corpus-operations.md:policy", expected)

        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        match = re.search(r"CURATED_DOCS=\$\{CURATED_DOCS:-([^}]+)\}", compose)
        self.assertIsNotNone(match)
        self.assertEqual(expected, match.group(1))

        example = ""
        for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
            if line.startswith("CURATED_DOCS="):
                example = line.split("=", 1)[1]
        self.assertEqual(expected, example)


class CuratedDocIngestTests(unittest.TestCase):
    def test_missing_mount_loads_the_public_github_copy(self):
        github = _GitHub(
            files={
                "docs/specular-core-public-profile.md": "# Specular Core\npublic machine profile",
            }
        )

        documents = asyncio.run(_load_curated_documents(github, _settings(), {}))

        profile = next(
            document
            for document in documents
            if document.path == "docs/specular-core-public-profile.md"
        )
        self.assertEqual("infra-public", profile.doc_type)
        self.assertIn("public machine profile", profile.text)
        self.assertEqual("curated-public", profile.metadata["source_class"])
        self.assertEqual("sha-docs/specular-core-public-profile.md", profile.metadata["source_sha"])
        self.assertNotIn(
            "atlas-corpus:docs/atlas-cv-private-boundary.md",
            github.requested,
        )

    def test_mounted_file_is_used_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "specular-core-public-profile.md"
            target.write_text("# Specular Core\nmounted machine profile\n", encoding="utf-8")
            github = _GitHub()

            async def refuse_profile(owner, repo, path):
                if path == "docs/specular-core-public-profile.md":
                    raise AssertionError("mounted profile should not be fetched")
                return await _GitHub.get_file_info(github, owner, repo, path)

            github.get_file_info = refuse_profile
            documents = asyncio.run(
                _load_curated_documents(github, _settings(docs_dir=tmp), {})
            )

        profile = next(
            document
            for document in documents
            if document.path == "docs/specular-core-public-profile.md"
        )
        self.assertIn("mounted machine profile", profile.text)

    def test_missing_curated_file_fails_before_the_index_is_written(self):
        github = _GitHub(missing={"docs/specular-core-public-profile.md"})
        with self.assertRaises(CuratedDocsError) as caught:
            asyncio.run(_load_curated_documents(github, _settings(), {}))
        message = str(caught.exception)
        self.assertIn("docs/specular-core-public-profile.md", message)
        self.assertIn("refresh refused", message)

        class Collection:
            def upsert(self, **kwargs):
                raise AssertionError("missing curated doc must not write the index")

            def get(self, **kwargs):
                raise AssertionError("missing curated doc must not read the index")

            def delete(self, **kwargs):
                raise AssertionError("missing curated doc must not delete from the index")

        async def embed_fn(*args, **kwargs):
            raise AssertionError("missing curated doc must not embed")

        real_get_file_info = GitHubFile

        async def get_file_info(self, owner, repo, path):
            del self, owner, repo
            if path == "docs/specular-core-public-profile.md":
                return None
            if path.startswith("docs/") and path.endswith(".md"):
                return real_get_file_info(
                    text=f"# {path}\npublic anchor",
                    sha="sha",
                    html_url=f"https://example.test/{path}",
                    download_url="",
                )
            if path.endswith("public-repository-classifications.json"):
                return real_get_file_info(
                    text='{"repositories":[]}',
                    sha="policy",
                    html_url="https://example.test/policy",
                    download_url="",
                )
            return None

        async def list_repos(self, owner):
            del self, owner
            return []

        async def list_html_under(self, owner, repo, prefix):
            del self, owner, repo, prefix
            return []

        with (
            patch("app.ingester.GitHub.get_file_info", get_file_info),
            patch("app.ingester.GitHub.list_repos", list_repos),
            patch("app.ingester.GitHub.list_html_under", list_html_under),
        ):
            with self.assertRaises(CuratedDocsError):
                asyncio.run(
                    run_ingest(None, _settings(), Collection(), embed_fn)
                )


if __name__ == "__main__":
    unittest.main()
