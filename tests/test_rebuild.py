"""Regression tests for the rebuild optimization paths."""

from __future__ import annotations

import json
import os
import pathlib

from ow2_patch.pairing import _build_structural_maps

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _hero_block(slug: str, *, name_en: str | None = None, name_cn: str | None = None) -> dict:
    hero = {"slug": slug, "abilities": [{"name_en": "Test Ability",
                                        "changes": [{"text_en": "Damage increased from 1 to 2."}]}]}
    if name_en:
        hero["name_en"] = name_en
    if name_cn:
        hero["name_cn"] = name_cn
    return {"type": "hero_update", "title": "Hero Updates", "heroes": [hero]}


def test_structural_maps_use_sorted_date_corpora_without_substring_false_positives():
    """The fast date-corpus scan must keep the old matching rules: ASCII names
    are word-bounded and case-insensitive, CJK names are plain substrings, and
    a mention in another patch on the same date still lands on that date."""
    patches = [
        # Same-day patches are aggregated: the first patch has only the word
        # "adventure" (not a Venture mention); the second really mentions her.
        {"date": "2023-06-01", "title": "Roadmap", "sections": [
            {"title": "Notes", "description": "A grand adventure begins.", "heroes": []}]},
        {"date": "2023-06-01", "title": "Hero Teaser", "sections": [
            {"title": "Notes", "description": "Venture joins the roster soon.", "heroes": []}]},
        # Accent/case variants take the case-folded prefilter, then confirm by regex.
        {"date": "2022-06-15", "title": "Patch Notes", "sections": [
            {"title": "Notes", "description": "LÚCIO received a new voice line.", "heroes": []}]},
        # CJK names keep case-sensitive substring matching.
        {"date": "2023-06-20", "title": "补丁说明", "sections": [
            {"title": "预告", "description": "新英雄弗蕾娅即将登场。", "heroes": []}]},
        {"date": "2023-08-01", "title": "Patch Notes", "sections": [
            _hero_block("venture", name_en="Venture")]},
        {"date": "2022-07-01", "title": "Patch Notes", "sections": [
            _hero_block("lucio", name_en="Lúcio")]},
        {"date": "2023-07-01", "title": "补丁说明", "sections": [
            _hero_block("freja", name_cn="弗蕾娅")]},
    ]

    earliest, mention = _build_structural_maps(pathlib.Path("unused"), patches=patches)

    assert earliest == {"venture": "2023-08-01", "lucio": "2022-07-01", "freja": "2023-07-01"}
    # "adventure" does not hit; the genuine same-date second patch does.
    assert mention["venture"] == "2023-06-01"
    assert mention["lucio"] == "2022-06-15"
    assert mention["freja"] == "2023-06-20"


def test_regenerate_all_does_not_rewrite_unchanged_patch_files(tmp_path):
    """Rebuilds are idempotent; a second pass must not dirty every patch file
    (mtime is the cheap observable — content-only assertions miss no-op writes)."""
    from ow2_patch.model import patch_to_dict
    from ow2_patch.parse import parse_patch_notes
    from ow2_patch.pipeline import regenerate_all

    data_dir = tmp_path / "data"
    (data_dir / "patches" / "en").mkdir(parents=True)
    patch = parse_patch_notes(
        (FIXTURES / "en_2026_08_11.html").read_text(encoding="utf-8"), "en", url="https://x"
    )[0]
    data = patch_to_dict(patch)
    patch_file = data_dir / "patches" / "en" / "2026-08-11-1.json"
    patch_file.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    manifest = {patch.id: {"hash": "sha256:old", "site": "en", "date": data["date"],
                           "title": data["title"], "url": data["url"]}}
    (data_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    regenerate_all(data_dir)
    before_bytes = patch_file.read_bytes()
    fixed_mtime = 1_700_000_000
    os.utime(patch_file, (fixed_mtime, fixed_mtime))

    regenerate_all(data_dir)

    assert patch_file.read_bytes() == before_bytes
    assert int(patch_file.stat().st_mtime) == fixed_mtime
