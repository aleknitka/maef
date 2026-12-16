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


# Mirrors `exclude_docs` in mkdocs.yml: internal plans and design notes are not published, nor bundled.
UNPUBLISHED = {
    "AGENTS_AS_CODE.md",
    "BACKEND_PLAN.md",
    "ENTERPRISE_SDLC_REPORT.md",
    "HARNESS_SENSITIVITY.md",
    "HER_BENCH.md",
    "DSPY.md",
    "HARBOR.md",
    "INSPECT.md",
    "M1_PLAN.md",
    "OPTIMISER.md",
    "PLAN_OF_ACTION.md",
    "PLUGINS.md",
    "PRODUCT.md",
    "ROADMAP.md",
    "TRACKING.md",
    "USE_CASES.md",
}


def test_every_published_document_is_in_the_bundle():
    full = (ROOT / "docs" / "llms-full.txt").read_text(encoding="utf-8")
    for path in sorted((ROOT / "docs").glob("*.md")):
        marker = f"# Source: docs/{path.name}"
        if path.name in UNPUBLISHED:
            assert marker not in full, f"{path.name} is internal and must not be published"
        else:
            assert marker in full
    assert "# Source: README.md" in full
    assert "# Source: packages/contracts/CONTRACTS.md" in full
    assert full.index("# Source: README.md") < full.index("# Source: docs/MANUAL.md")


def test_the_index_lists_every_published_document():
    index = (ROOT / "docs" / "llms.txt").read_text(encoding="utf-8")
    for path in sorted((ROOT / "docs").glob("*.md")):
        if path.name not in UNPUBLISHED:
            assert f"(docs/{path.name})" in index


def test_the_site_nav_lists_every_document():
    """A new page under docs/ must be added to mkdocs.yml, or it is built but invisible in the sidebar."""
    nav = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    for path in sorted((ROOT / "docs").glob("*.md")):
        if path.name != "index.md":
            assert path.name in nav, f"{path.name} is not in the mkdocs nav"
