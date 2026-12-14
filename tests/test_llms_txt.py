"""The agent-readable documentation bundle: every document is in it, and the committed files are current."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_committed_bundles_are_current():
    done = subprocess.run(
        [sys.executable, "scripts/build_llms_txt.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_every_document_is_in_the_bundle():
    full = (ROOT / "docs" / "llms-full.txt").read_text(encoding="utf-8")
    for path in sorted((ROOT / "docs").glob("*.md")):
        assert f"# Source: docs/{path.name}" in full
    assert "# Source: README.md" in full
    assert "# Source: packages/contracts/CONTRACTS.md" in full
    assert full.index("# Source: README.md") < full.index("# Source: docs/MANUAL.md")


def test_the_index_lists_every_document():
    index = (ROOT / "docs" / "llms.txt").read_text(encoding="utf-8")
    for path in sorted((ROOT / "docs").glob("*.md")):
        assert f"(docs/{path.name})" in index


def test_the_site_nav_lists_every_document():
    """A new page under docs/ must be added to mkdocs.yml, or it is built but invisible in the sidebar."""
    nav = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    for path in sorted((ROOT / "docs").glob("*.md")):
        if path.name != "index.md":
            assert path.name in nav, f"{path.name} is not in the mkdocs nav"
