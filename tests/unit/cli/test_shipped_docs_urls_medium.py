from __future__ import annotations

import pytest

from tests.unit.cli.test_shipped_docs_urls import (
    _CONTRIBUTOR_REFERENCE_ALLOWED_FILES,
    REPO_ROOT,
    _contributor_reference_files,
    _contributor_references,
    _link_surface_files,
    _repo_path_citations,
    _site_owned_pages,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def test_link_surfaces_do_not_cite_site_owned_pages_by_repo_path() -> None:
    site_owned = _site_owned_pages()
    hits: list[str] = []
    for path in _link_surface_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(REPO_ROOT).as_posix()
        for cited in _repo_path_citations(text, site_owned):
            hits.append(f"{rel}: {cited}")
    assert hits == [], f"cite the published https://benchbox.dev/docs/...html URL instead of a repo path: {hits}"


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
