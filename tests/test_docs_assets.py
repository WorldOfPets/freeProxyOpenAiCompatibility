from __future__ import annotations

from pathlib import Path

from scripts.check_docs_links import iter_links

ROOT = Path(__file__).resolve().parents[1]


def test_desktop_screenshots_are_all_referenced() -> None:
    """Keep docs/images/desktop free of orphaned screenshots."""
    docs = ROOT / "docs" / "desktop.md"
    referenced = {
        Path(destination).name
        for _, destination in iter_links(docs)
        if destination.startswith("images/desktop/")
    }
    available = {path.name for path in (ROOT / "docs" / "images" / "desktop").glob("*.png")}

    assert available, "docs/images/desktop should contain launcher screenshots"
    assert referenced == available


def test_ui_screenshots_are_all_referenced() -> None:
    """Keep docs/images/ui free of orphaned screenshots."""
    docs = ROOT / "docs" / "ui.md"
    referenced = {
        Path(destination).name
        for _, destination in iter_links(docs)
        if destination.startswith("images/ui/")
    }
    available = {path.name for path in (ROOT / "docs" / "images" / "ui").glob("*.png")}

    assert referenced == available
