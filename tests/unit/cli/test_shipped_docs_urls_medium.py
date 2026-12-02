from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

REPO_ROOT = Path(__file__).resolve().parents[3]
BENCHBOX_ROOT = REPO_ROOT / "benchbox"
_SCAN_SUFFIXES = {".py", ".md", ".txt", ".rst", ".json", ".toml", ".yaml", ".yml"}


def _shipped_text_files() -> list[Path]:
    return sorted(path for path in BENCHBOX_ROOT.rglob("*") if path.is_file() and path.suffix in _SCAN_SUFFIXES)


_OWNERSHIP_MANIFEST = REPO_ROOT / "quality" / "docs-ownership.json"
_LINK_SURFACES = (
    "README.md",
    "CONTRIBUTING.md",
    "docker/velox/README.md",
    "examples",
    "benchbox/core/cost/README.md",
    "benchbox/core/tuning/templates/README.md",
    "benchbox/core/write_primitives/README.md",
    "results-data/README.md",
    "results-data/SEED_CORPUS_SPEC.md",
)


def _site_owned_pages() -> frozenset[str]:
    files = json.loads(_OWNERSHIP_MANIFEST.read_text(encoding="utf-8"))["files"]
    return frozenset(path for path, owner in files.items() if owner == "site-owned")


def _repo_path_matcher(site_owned: frozenset[str]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(page) for page in sorted(site_owned, key=len, reverse=True))
    return re.compile(rf"(?<![\w\-/.])(?:\.{{1,2}}/)*(?:\./)?({alternatives})(?![\w\-]|\.\w)")


def _repo_path_citations(text: str, site_owned: frozenset[str]) -> list[str]:
    return [match.group(1) for match in _repo_path_matcher(site_owned).finditer(text)]


def _link_surface_files() -> list[Path]:
    paths: list[Path] = []
    for entry in _LINK_SURFACES:
        root = REPO_ROOT / entry
        if root.is_dir():
            paths.extend(p for p in root.rglob("*") if p.is_file() and p.suffix in {".md", ".py"})
        else:
            paths.append(root)
    paths.extend(path for path in _shipped_text_files() if path.suffix in {".py", ".md"})
    return sorted(set(paths))


def test_link_surfaces_do_not_cite_site_owned_pages_by_repo_path() -> None:
    site_owned = _site_owned_pages()
    hits: list[str] = []
    for path in _link_surface_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(REPO_ROOT).as_posix()
        for cited in _repo_path_citations(text, site_owned):
            hits.append(f"{rel}: {cited}")
    assert hits == [], f"cite the published https://benchbox.dev/docs/...html URL instead of a repo path: {hits}"


_CONTRIBUTOR_REFERENCE_RE = re.compile(
    r"\badr-[a-z0-9]"
    r"|/adr/"
    r"|\bPR\s*#\d+"
    r"|docs/internal/"
    r"|docs/agent/"
    r"|(?<![\w.-])_project/",
    re.IGNORECASE,
)
_CONTRIBUTOR_DOCS = frozenset(
    {
        "CONTRIBUTING.md",
        "examples/CONTRIBUTING.md",
        "results-data/README.md",
        "results-data/SEED_CORPUS_SPEC.md",
    }
)
_CONTRIBUTOR_REFERENCE_ALLOWED_FILES = frozenset(
    {
        "benchbox/core/tuning/policy_generation.py",
        "benchbox/sql_compat/baseline_tool.py",
        "benchbox/sql_compat/inventory.py",
        "benchbox/core/expected_results/reference_digests/tpch_value_digests_sf1.json",
        "benchbox/core/tuning/profiles/template_evidence.yaml",
    }
)


def _contributor_reference_files() -> list[Path]:
    paths = set(_link_surface_files()) | set(_shipped_text_files())
    return sorted(path for path in paths if path.relative_to(REPO_ROOT).as_posix() not in _CONTRIBUTOR_DOCS)


def _contributor_references(text: str) -> list[str]:
    return [match.group(0) for match in _CONTRIBUTOR_REFERENCE_RE.finditer(text)]


def test_user_surfaces_do_not_cite_contributor_material() -> None:
    hits: list[str] = []
    for path in _contributor_reference_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _CONTRIBUTOR_REFERENCE_ALLOWED_FILES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), start=1):
            for cited in _contributor_references(line):
                hits.append(f"{rel}:{number}: {cited}")
    assert hits == [], f"user-facing text cites contributor material; state the user-relevant fact instead: {hits}"
