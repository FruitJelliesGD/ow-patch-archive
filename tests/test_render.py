"""Markdown archive rendering rules."""

from __future__ import annotations

import pathlib
import re

from ow2_patch.model import GenericBlock, HeroUpdate, Patch, Section
from ow2_patch.render import render_md

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_developer_comments_are_not_markdown_italic():
    """Official developer comments are plain text on the website, so the
    archive must not wrap section/block/hero dev notes in *emphasis* markers."""
    patch = Patch(
        id="en-2026-12-18-1", site="en", date="2026-12-18", url="https://x",
        title="Overwatch Retail Patch Notes – December 18, 2026",
        sections=[
            Section(type="generic_update", title="6v6 Hero Updates",
                    dev="Developer Comments: section note"),
            Section(type="generic_update", title="Notes", blocks=[
                GenericBlock(title="Block", body="Body text",
                             dev="Developer Comments: block note")]),
            Section(type="hero_update", title="Tank", heroes=[
                HeroUpdate(slug="junker-queen", name_en="Junker Queen",
                           dev_note="Developer Comments: hero note")]),
        ],
    )
    md = render_md(patch)
    assert "开发者注：Developer Comments: section note" in md
    assert "开发者注：Developer Comments: block note" in md
    assert "开发者注：Developer Comments: hero note" in md
    assert "*开发者注" not in md
    assert "开发者注：Developer Comments: section note*" not in md


def test_dev_note_css_is_not_italic():
    css = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
    block = re.search(r"\.dev-note\s*\{([^}]*)\}", css)
    assert block, "missing .dev-note CSS rule"
    assert "font-style: normal" in block.group(1)
    assert "font-style: italic" not in block.group(1)


def test_archived_markdown_has_no_italic_developer_note_wrappers():
    offenders = []
    for path in (ROOT / "data" / "archive").rglob("*.md"):
        if "*开发者注：" in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []
