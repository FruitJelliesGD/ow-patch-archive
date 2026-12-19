"""Parse Overwatch patch notes HTML (EN + CN share the same DOM classes) into Patch objects.

The NetEase (CN) pages contain unclosed <div> tags, which makes tree-based patch
discovery unreliable. We therefore split the HTML *textually* at patch/section opening
tags, then parse each slice independently — cross-boundary contamination is impossible
regardless of malformed nesting. Legacy pages (OW1 era) without the modern section
structure are parsed structurally (headings + hero markers + nested lists) so they
render like modern patches; pages that yield no structure degrade to a raw_text blob
so content is never lost.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, NavigableString, Tag

from .model import (
    AbilityUpdate,
    Change,
    GenericBlock,
    HeroUpdate,
    MapUpdate,
    Patch,
    Perk,
    Section,
    StadiumItem,
)
from .names import NameResolver

ROLE_MAP = {
    "Tank": "tank",
    "Damage": "damage",
    "Support": "support",
    "重装": "tank",
    "输出": "damage",
    "支援": "support",
}

_EN_PERK_RE = re.compile(
    r"^(.*?)\s*[-–]\s*(Minor|Major) Perk\s*(?:\((?:5v5|6v6)\))?\s*$", re.I)
# the （5v5）/（6v6） suffix appears only on the Contentstack-format CN page
# (防护屏障——主要威能（6v6）); normal CN pages carry no suffix
_CN_PERK_RE = re.compile(r"^(.*?)——(主要|次级)威能(?:（5v5）|（6v6）)?\s*$")
_CN_TITLE_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
# Contentstack-format hero names may carry a 全新/重做 marker (斩仇（全新）)
_CN_HERO_NAME_SUFFIX_RE = re.compile(r"^(.*?)(?:（全新）|（重做）)\s*$")

# Stadium hero-item markers: "<strong>Name - Power</strong>" or
# "<strong>Name - <Rarity> <Type> Hero Item</strong>" (EN), with the optional
# trailing body variant ("Aftershock - Power Increased secondary shockwave…").
_EN_ITEM_RE = re.compile(
    r"^(.*?)\s*-\s*((?:Power)|(?:(?:Common|Rare|Epic|Legendary|Mythic)\s+"
    r"(?:Weapon|Ability|Survival)\s+Hero\s+Item))\.?(?:\s+(.*))?$",
    re.I)
_CN_ITEM_RE = re.compile(
    r"^(.*?)——((?:异能)|(?:(?:普通|稀有|史诗|传说|神话)(?:武器|技能|生存)英雄物品))"
    r"\.?(?:\s*(.*))?$")
_EN_ITEM_RARITY_KIND = re.compile(
    r"^(Common|Rare|Epic|Legendary|Mythic)\s+(Weapon|Ability|Survival)\s+Hero\s+Item$", re.I)
_CN_ITEM_RARITY_KIND = re.compile(r"^(普通|稀有|史诗|传说|神话)(武器|技能|生存)英雄物品$")
_CN_ITEM_KIND = {"武器": "weapon", "技能": "ability", "生存": "survival"}

# before/after label that pairs the two following images in a CN map block
_MAP_LABELS = {"修改前与修改后", "Before and After"}
_MAP_BLOCK_TITLES = {"地图更新", "Map Updates"}

# split at opening tags whose class list contains the exact token "PatchNotes-patch"/"PatchNotes-section"
_PATCH_SPLIT_RE = re.compile(r'(?=<div\s+class="(?:[^"]*\s)?PatchNotes-patch(?:\s|"))')
_SECTION_SPLIT_RE = re.compile(r'(?=<div\s+class="(?:[^"]*\s)?PatchNotes-section(?:\s|"))')

# Contentstack-format CN patch blocks: a flat sequence of
# <div contentstack-field-context=... contentstack-unique-entry-key="sections[N].<type>.<field>">
# siblings with NO PatchNotes-patch/section wrappers (the official CN site renders
# some patches in this raw format, e.g. the 2026-02-11 Season 1 patch). Without
# this parser the whole block is silently dropped by the wrapper-class split.
_CS_SECTION_KEY_RE = re.compile(r"sections\[(\d+)\]\.(hero_update|generic_update)(?:\.(.*))?")
_CS_UPDATE_KEY_RE = re.compile(r"updates\[(\d+)\]\.update\.(title|description|dev_comment)")
_CS_HERO_KEY_RE = re.compile(r"heroes\[(\d+)\]\.hero\.(hero_name|change_description|dev_comment|metadata\.\w+)")


def parse_patch_notes(html: str, site: str, url: str = "",
                      resolver: NameResolver | None = None) -> list[Patch]:
    """Parse all patches contained in one month page."""
    patches: list[Patch] = []
    untitled_chunks: list[str] = []
    for chunk in _PATCH_SPLIT_RE.split(html):
        if "PatchNotes-patch" not in chunk:
            continue
        patch = _parse_patch_chunk(chunk, site, url, resolver=resolver)
        if patch:
            patches.append(patch)
        elif _is_untitled_content_chunk(chunk):
            # CN hybrid format: a Contentstack title div is followed by a classic
            # PatchNotes-patch block that carries no patch title element (only
            # h4 section titles), so the block alone parses to nothing. Keep it
            # to graft onto the title-only Contentstack patch below.
            untitled_chunks.append(chunk)
    if "contentstack-unique-entry-key" in html:
        pending = iter(untitled_chunks)
        for patch in _parse_contentstack_patches(html, site, url):
            if not patch.sections:
                chunk = next(pending, None)
                if chunk is not None:
                    sections = _split_sections(chunk)
                    if sections:
                        patch.sections = [_parse_section(s, site) for s in sections]
                        # the grafted classic block supersedes any raw-text
                        # fallback captured from unrecognized Contentstack keys
                        patch.raw_text = None
            patches.append(patch)
    # seq within same date
    seen: dict[str, int] = {}
    for patch in patches:
        seen[patch.date] = seen.get(patch.date, 0) + 1
        patch.seq = seen[patch.date]
        patch.id = f"{patch.site}-{patch.date}-{patch.seq}"
    return patches


# a classic content block with section structure but no patch title element
# (h1-h3 or .PatchNotes-patchTitle) — the body half of a hybrid patch whose
# title is a preceding Contentstack div
_UNTITLED_HEADING_RE = re.compile(r"<h[123]\b", re.I)


def _is_untitled_content_chunk(chunk: str) -> bool:
    return ("PatchNotes-section" in chunk
            and "PatchNotes-patchTitle" not in chunk
            and not _UNTITLED_HEADING_RE.search(chunk))


def _parse_contentstack_patches(html: str, site: str, url: str) -> list[Patch]:
    """Group the Contentstack divs into patches (a `title` key starts a new
    group, supporting multiple blocks per page) and parse each group."""
    soup = BeautifulSoup(html, "lxml")
    groups: list[list[Tag]] = []
    current: list[Tag] = []
    for div in soup.find_all("div", attrs={"contentstack-unique-entry-key": True}):
        if (div.get("contentstack-unique-entry-key") or "") == "title" and current:
            groups.append(current)
            current = []
        current.append(div)
    if current:
        groups.append(current)
    return [p for p in (_parse_contentstack_patch(g, site, url) for g in groups) if p]


def _parse_contentstack_patch(divs: list[Tag], site: str, url: str) -> Patch | None:
    title = ""
    sections: dict[int, Section] = {}
    heroes: dict[tuple[int, int], HeroUpdate] = {}
    blocks: dict[tuple[int, int], GenericBlock] = {}
    for div in divs:
        key = div.get("contentstack-unique-entry-key") or ""
        if key == "title":
            title = _text(div)
            continue
        m = _CS_SECTION_KEY_RE.match(key)
        if not m:
            continue
        idx, kind, rest = int(m.group(1)), m.group(2), m.group(3) or ""
        sec = sections.setdefault(idx, Section(type=kind))
        if rest == "title":
            sec.title = _text(div)
            sec.role = ROLE_MAP.get(sec.title or "")
        elif rest == "description":
            sec.description = _rich_text(div)
        elif rest == "dev_comment":
            sec.dev = _text(div)
        elif rest.startswith("updates["):
            um = _CS_UPDATE_KEY_RE.match(rest)
            if not um:
                continue
            block = blocks.setdefault((idx, int(um.group(1))), GenericBlock())
            field = um.group(2)
            if field == "title":
                block.title = _text(div)
            elif field == "description":
                block.body = _rich_text(div)
            else:
                block.dev = _text(div)
        elif rest.startswith("heroes["):
            hm = _CS_HERO_KEY_RE.match(rest)
            if not hm or hm.group(2).startswith("metadata."):
                continue  # icon/asset guids: hex strings, no URL — skip
            hero = heroes.setdefault((idx, int(hm.group(1))), HeroUpdate())
            field = hm.group(2)
            if field == "hero_name":
                name = _text(div)
                suffix = _CN_HERO_NAME_SUFFIX_RE.match(name)
                hero.name_cn = (suffix.group(1) if suffix else name) or None
            elif field == "change_description":
                hero.general, hero.perks, hero.stadium_items = _parse_general_updates(div, site)
            else:  # dev_comment
                hero.dev_note = _text(div) or None

    if not title:
        return None
    date = _patch_date_from_title(title)
    if not date:
        return None
    parsed_sections: list[Section] = []
    for idx in sorted(sections):
        sec = sections[idx]
        sec.heroes = [heroes[(idx, k)] for k in sorted(k for (i, k) in heroes if i == idx)]
        for hero in sec.heroes:
            hero.role = sec.role
        sec.blocks = [blocks[(idx, k)] for k in sorted(k for (i, k) in blocks if i == idx)]
        parsed_sections.append(sec)
    if parsed_sections:
        return Patch(site=site, date=date, url=url, title=title, sections=parsed_sections)
    # a title-only group (hybrid layout, or a Contentstack key shape this parser
    # does not know yet): degrade to raw_text so content is never lost, matching
    # the wrapper-class path (_parse_patch_chunk)
    raw_text = _contentstack_raw_text(divs)
    return Patch(site=site, date=date, url=url, title=title, raw_text=raw_text or None)


def _contentstack_raw_text(divs: list[Tag]) -> str | None:
    """Flatten every non-title Contentstack div of a group into rich text."""
    parts: list[str] = []
    for div in divs:
        if (div.get("contentstack-unique-entry-key") or "") == "title":
            continue
        text = _rich_text(div) or _text(div)
        if text:
            parts.append(text)
    return "\n\n".join(parts) or None


def _patch_date_from_title(title: str) -> str | None:
    """Contentstack patches carry no .anchor[id^='patch-']; the CN title regex
    is the only date source."""
    m = _CN_TITLE_DATE_RE.search(title)
    if not m:
        return None
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def _parse_patch_chunk(chunk: str, site: str, url: str,
                       resolver: NameResolver | None = None) -> Patch | None:
    if "PatchNotes-patch" not in chunk:
        return None
    soup = BeautifulSoup(chunk, "lxml")
    title_el = soup.select_one(".PatchNotes-patchTitle") or soup.find(["h1", "h2", "h3"])
    title = _text(title_el)
    if not title:
        return None

    date = _patch_date(soup, title, site)
    if not date:
        return None

    sections = _split_sections(chunk)
    if not sections:
        legacy = _parse_legacy_chunk(soup, site, resolver)
        if legacy:
            legacy.url = url
            legacy.title = title
            legacy.date = date
            return legacy
        # drop site chrome (Top-of-post buttons, pagination) from the legacy fallback
        for el in soup.select(".PatchNotesTop, .PatchNotesPagination"):
            el.decompose()
        return Patch(
            site=site, date=date, url=url, title=title,
            raw_text=_rich_text(soup),
        )
    return Patch(site=site, date=date, url=url, title=title,
                 sections=[_parse_section(s, site) for s in sections])


def _split_sections(chunk: str) -> list[str]:
    """Textually slice a patch chunk into per-section fragments at section opening tags."""
    parts = _SECTION_SPLIT_RE.split(chunk)
    return [p for p in parts if "PatchNotes-section" in p]


def _patch_date(soup: BeautifulSoup, title: str, site: str) -> str | None:
    anchor = soup.select_one(".anchor[id^='patch-']")
    if anchor:
        m = re.match(r"patch-(\d{4})-(\d{2})-(\d{2})", anchor.get("id", ""))
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    if site == "cn":
        m = _CN_TITLE_DATE_RE.search(title)
        if m:
            return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return None


def _parse_section(fragment: str, site: str) -> Section:
    soup = BeautifulSoup(fragment, "lxml")
    # a trailing Contentstack-format block lands inside the last textual chunk;
    # keep it out of the empty-last-section description fallback below
    for el in soup.select("[contentstack-unique-entry-key]"):
        el.decompose()
    title = _text(soup.select_one(".PatchNotes-sectionTitle"))
    classes = _first_class(soup)
    is_map = "PatchNotes-section-map_update" in (classes or [])
    is_hero = "PatchNotes-section-hero_update" in (classes or [])

    section = Section(
        type="map_update" if is_map else ("hero_update" if is_hero else "generic_update"),
        title=title,
        role=ROLE_MAP.get(title or ""),
        description=_rich_text(soup.select_one(".PatchNotes-sectionDescription")),
        dev=_section_dev(soup),
    )
    if is_map:
        # EN pages carry the map before/after sliders in dedicated sections
        section.maps = _parse_map_updates(soup)
    else:
        for hero_div in soup.select(".PatchNotesHeroUpdate"):
            section.heroes.append(_parse_hero(hero_div, section.role, site))
        for block_div in soup.select(".PatchNotesGeneralUpdate"):
            block = _parse_generic_block(block_div)
            # CN pages render map updates inside the "地图更新" generic block as
            # a title/img sequence; extract the pairs and drop the block body so
            # the flattened text does not duplicate the images
            if block.title in _MAP_BLOCK_TITLES and not section.maps:
                maps = _parse_cn_map_block(block_div)
                if maps:
                    section.maps = maps
                    block.body = None
            section.blocks.append(block)

    if not section.heroes and not section.blocks and not section.maps and section.description is None:
        section.description = _section_fallback_text(soup)
    return section


def _section_fallback_text(soup: BeautifulSoup) -> str | None:
    """Text for a section with no recognised structured content.

    Keep genuinely unknown body content, but exclude the section heading and a
    direct developer comment: both already have dedicated fields. Serializing
    the whole section for a dev-only/empty generic section used to put the
    heading and the same developer comment into `description` as well, which
    rendered a duplicated paragraph (often styled as a second italic note).
    """
    section = soup.find("div", class_="PatchNotes-section")
    if section is None:
        return _rich_text(soup) or None
    clone = BeautifulSoup(str(section), "lxml")
    root = clone.find("div", class_="PatchNotes-section") or clone
    for el in root.find_all(recursive=False):
        classes = set(el.get("class") or [])
        if "PatchNotes-sectionTitle" in classes or "PatchNotes-dev" in classes:
            el.decompose()
    return _rich_text(clone) or None


def _section_dev(soup: BeautifulSoup) -> str | None:
    """Section-level developer comment: a .PatchNotes-dev that is a DIRECT child
    of the section (e.g. the Hero Updates intro) rather than of a hero/block."""
    sec = soup.find("div", class_="PatchNotes-section")
    if sec is None:
        return None
    for el in sec.find_all("div", class_="PatchNotes-dev", recursive=False):
        text = _text(el)
        if text:
            return text
    return None


def _parse_map_updates(soup: BeautifulSoup) -> list[MapUpdate]:
    """EN map sections: .PatchNotesMapUpdate blocks with a name (repeated
    sliders may leave it empty — carry the last non-empty name forward) and a
    blz-comparison-slider holding before/after blz-image slots."""
    maps: list[MapUpdate] = []
    last_name: str | None = None
    for mu in soup.select(".PatchNotesMapUpdate"):
        name = _text(mu.select_one(".PatchNotesMapUpdate-name"))
        if name:
            last_name = name
        for slider in mu.select("blz-comparison-slider"):
            before = _slot_image(slider, "before")
            after = _slot_image(slider, "after")
            if before and after:
                maps.append(MapUpdate(area=last_name, before=before, after=after))
    return maps


def _slot_image(slider: Tag, slot: str) -> str | None:
    img = slider.find("blz-image", attrs={"slot": slot})
    if img is None:
        return None
    src = img.get("src")
    return src if src and src.startswith("https://") else None


def _parse_cn_map_block(div: Tag) -> list[MapUpdate]:
    """CN map blocks: a sequence of .PatchNotesGeneralUpdate-title elements
    (map name "釜山——占领要点", area "城区", label "修改前与修改后") interleaved
    with <p><img> pairs. Each label pairs the next two images (before, after).
    Returns [] when the block holds no image pairs."""
    maps: list[MapUpdate] = []
    map_name: str | None = None
    area: str | None = None
    pending: list[str] = []

    def flush() -> None:
        while len(pending) >= 2:
            maps.append(MapUpdate(map_name=map_name, area=area,
                                  before=pending[0], after=pending[1]))
            del pending[:2]

    for child in div.children:
        if not isinstance(child, Tag):
            continue
        if child.name == "div" and "PatchNotesGeneralUpdate-title" in child.get("class", []):
            text = _text(child)
            if not text:
                continue
            if text in _MAP_LABELS:
                flush()
                continue
            if "——" in text:
                map_name = text
                area = None
            else:
                area = text
        elif child.name == "p":
            img = child.find("img")
            if img is not None:
                src = img.get("src")
                if src and src.startswith("https://"):
                    pending.append(src)
    flush()
    return maps


def _first_class(soup: BeautifulSoup) -> list[str]:
    sec = soup.find("div", class_="PatchNotes-section")
    return sec.get("class", []) if sec else []


def _parse_hero(hero_div: Tag, role: str | None, site: str) -> HeroUpdate:
    name = _text(hero_div.select_one(".PatchNotesHeroUpdate-name"))
    body = hero_div.select_one(".PatchNotesHeroUpdate-body") or hero_div
    dev_note = _text(body.select_one(".PatchNotes-dev"))

    hero = HeroUpdate(name_en=name if site == "en" else None,
                      name_cn=name if site == "cn" else None,
                      role=role,
                      icon=_icon(hero_div, ".PatchNotesHeroUpdate-icon"),
                      dev_note=dev_note or None)

    general_div = body.select_one(".PatchNotesHeroUpdate-generalUpdates")
    if general_div:
        hero.general, hero.perks, hero.stadium_items = _parse_general_updates(general_div, site)

    abilities_list = body.select_one(".PatchNotesHeroUpdate-abilitiesList")
    if abilities_list:
        for ab_div in abilities_list.select(".PatchNotesAbilityUpdate"):
            hero.abilities.append(_parse_ability(ab_div, site))
    return hero


def _parse_general_updates(div: Tag, site: str) -> tuple[list[str], list[Perk], list[StadiumItem]]:
    general: list[str] = []
    perks: list[Perk] = []
    items: list[StadiumItem] = []
    current: Perk | None = None
    current_item: StadiumItem | None = None
    for child in div.children:
        if not isinstance(child, Tag):
            continue
        if child.name == "p":
            text = _text(child)
            item = _item_marker(text, site)
            if item is not None:
                # Stadium item markers ("Name - Power" / "名——稀有武器英雄物品")
                # are detected before perk markers (perks use Minor|Major Perk /
                # 主要|次级威能, so the patterns never overlap)
                current = None
                current_item = item
                items.append(item)
                continue
            perk_name = _perk_name(text, site)
            if perk_name is not None:
                current = Perk(**{f"name_{site}": perk_name})
                current_item = None  # a new block always resets the other's state
                perks.append(current)
            elif text and not _is_dev(child):
                general.append(text)
        elif child.name == "ul":
            lines = [_text(li) for li in child.find_all("li")]
            lines = [ln for ln in lines if ln]
            if not lines:
                continue
            if current is not None:
                if site == "en":
                    current.lines_en = lines
                else:
                    current.lines_cn = lines
                current.status = _perk_status(current, site)
                current = None
            elif current_item is not None:
                if site == "en":
                    current_item.lines_en = lines
                else:
                    current_item.lines_cn = lines
                current_item.status = _status_from_lines(lines, site)
                current_item = None
            else:
                general.extend(lines)
    return general, [p for p in perks if p is not None], items


def _item_marker(text: str, site: str) -> StadiumItem | None:
    """Stadium item marker line -> StadiumItem, else None. The full marker line
    is kept in raw_text for hash fidelity; an inline body ("Aftershock - Power
    Increased…") becomes the first change line."""
    if not text:
        return None
    m = (_EN_ITEM_RE if site == "en" else _CN_ITEM_RE).match(text)
    if not m:
        return None
    name, marker, body = m.group(1).strip(), m.group(2), (m.group(3) or "").strip()
    kind, rarity = _item_kind_rarity(marker, site)
    lines = [body] if body else []
    return StadiumItem(
        **{f"name_{site}": name or None},
        kind=kind,
        rarity=rarity,
        lines_en=lines if site == "en" else [],
        lines_cn=lines if site == "cn" else [],
        raw_text=[text],
    )


def _item_kind_rarity(marker: str, site: str) -> tuple[str | None, str | None]:
    if site == "en":
        m = _EN_ITEM_RARITY_KIND.match(marker)
        if m:
            return m.group(2).lower(), m.group(1)
        return "power", None
    m = _CN_ITEM_RARITY_KIND.match(marker)
    if m:
        return _CN_ITEM_KIND[m.group(2)], m.group(1)
    return "power", None


def _perk_name(text: str, site: str) -> str | None:
    if not text:
        return None
    if site == "en":
        m = _EN_PERK_RE.match(text)
        return m.group(1).strip() if m else None
    m = _CN_PERK_RE.match(text)
    return m.group(1).strip() if m else None


def _perk_status(perk: Perk, site: str) -> str:
    lines = perk.lines_en if site == "en" else perk.lines_cn
    return _status_from_lines(lines, site)


def _status_from_lines(lines: list[str], site: str) -> str:
    for line in lines:
        s = line.strip().rstrip(".。")
        if site == "en":
            if s == "Removed":
                return "removed"
            if s == "New":
                return "added"
            if "Reworked" in line:
                return "reworked"
            if "Moved from" in line:
                return "moved"
        else:
            if s == "已移除":
                return "removed"
            if s == "新增":
                return "added"
            if "重做" in line:
                return "reworked"
            if "改为" in line:
                return "moved"
    return "changed"


def _parse_ability(ab_div: Tag, site: str) -> AbilityUpdate:
    name = _text(ab_div.select_one(".PatchNotesAbilityUpdate-name"))
    ability = AbilityUpdate(**{f"name_{site}": name or None},
                            icon=_icon(ab_div, ".PatchNotesAbilityUpdate-icon"))
    detail = ab_div.select_one(".PatchNotesAbilityUpdate-detailList")
    if detail:
        for li in detail.find_all("li"):
            # Keep inline emphasis markers (e.g. the italic "applies to both
            # 5v5 and 6v6" changes) while ordinary lines stay single-line and
            # otherwise identical to the old flat-text extraction.
            text = _inline_flat(li)
            if not text:
                continue
            change = Change(**{f"text_{site}": text})
            _extract_numbers(change, text, site)
            ability.changes.append(change)
    return ability


def _extract_numbers(change: Change, text: str, site: str) -> None:
    from .extract import extract_change

    result = extract_change(text, site)
    change.metric = result.metric
    change.before = result.before
    change.after = result.after
    change.by = result.by
    change.by_pct = result.by_pct
    change.raw_metric = result.raw_metric
    change.unit = result.unit


def _parse_generic_block(div: Tag) -> GenericBlock:
    title = _text(div.select_one(".PatchNotesGeneralUpdate-title"))
    body = _rich_text(div.select_one(".PatchNotesGeneralUpdate-description"))
    dev = _text(div.select_one(".PatchNotes-dev"))
    if title is None and body is None:
        body = _rich_text(div) or None
    return GenericBlock(title=title or None, body=body or None, dev=dev or None)


def _text(el: Tag | None) -> str | None:
    if el is None:
        return None
    return _normalize_text(el.get_text(" ", strip=True)) or None


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------
# Structure-preserving extraction (paragraphs / lists / line breaks)
# ---------------------------------------------------------------------------

_BLOCK_GROUP_TAGS = {"html", "body", "div", "blockquote", "section", "article", "main",
                     "table", "tbody", "thead", "tr"}
_BLOCK_LINE_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "dt", "dd"}


def _rich_text(el: Tag | None) -> str | None:
    """Serialize block-level content preserving paragraphs, lists and breaks.

    <p>/headings become paragraph lines, <br> a soft line break, <ul>/<ol> items
    "- " prefixed lines (nested lists indented 2 spaces per level). Used for
    generic block bodies, section descriptions and the legacy raw_text fallback
    so multi-line official content survives parsing instead of being flattened.
    """
    if el is None:
        return None
    text = _block_lines(el)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() or None


def _block_lines(el, depth: int = 0) -> str:
    """Recursively serialize block-level children of `el` into rich text blocks."""
    blocks: list[str] = []
    for child in el.children:
        if not isinstance(child, Tag):
            continue
        name = child.name
        if name in ("ul", "ol"):
            blocks.append(_list_lines(child, depth))
        elif name in _BLOCK_GROUP_TAGS:
            blocks.append(_block_lines(child, depth))
        elif name in _BLOCK_LINE_TAGS:
            text = _inline_text(child)
            if text:
                blocks.append(("  " * depth) + text)
    return "\n\n".join(b for b in blocks if b)


def _list_lines(list_el: Tag, depth: int = 0) -> str:
    """Serialize a <ul>/<ol> into "- " prefixed lines, nested lists indented."""
    lines: list[str] = []
    for li in list_el.find_all("li", recursive=False):
        text = _li_text(li)
        if text:
            lines.append(("  " * depth) + "- " + text)
        for nested in li.find_all(["ul", "ol"], recursive=False):
            lines.append(_list_lines(nested, depth + 1))
    return "\n".join(lines)


def _li_text(li: Tag) -> str:
    """Inline text of an <li>, excluding any nested list (rendered separately)."""
    parts = []
    for node in li.children:
        if isinstance(node, NavigableString):
            parts.append(str(node))
        elif isinstance(node, Tag) and node.name not in ("ul", "ol"):
            parts.append(_inline_raw(node))
    return _normalize_inline("".join(parts))


def _inline_text(el) -> str:
    """Flatten inline content to text; <br> -> newline; media/list tags skipped."""
    return _normalize_inline(_inline_raw(el))


def _inline_flat(el) -> str:
    """Inline content with emphasis markers kept but whitespace flattened."""
    return _normalize_text(_inline_raw(el))


def _inline_raw(el, in_strong: bool = False, in_italic: bool = False) -> str:
    """Concatenate inline content verbatim (spaces between adjacent fragments
    are preserved here; normalization happens once at the top level).

    <strong>/<b> emphasis is encoded as markdown-style **bold**, <em>/<i> as
    _italic_, <a href> as [text](url) and <img> as ![alt](src) (https only)
    so the web renderer and the markdown archive can both restore them.
    Nested emphasis of the same kind keeps only one pair of markers; bold and
    italic use distinct characters so they can nest and touch unambiguously
    (e.g. **_both_**, _**both**_).
    """
    wrap_strong = isinstance(el, Tag) and el.name in ("strong", "b") and not in_strong
    wrap_italic = isinstance(el, Tag) and el.name in ("em", "i") and not in_italic
    if wrap_strong:
        in_strong = True
    if wrap_italic:
        in_italic = True
    parts = []
    for node in el.children:
        if isinstance(node, NavigableString):
            parts.append(str(node))
        elif isinstance(node, Tag):
            name = node.name
            if name == "br":
                parts.append("\n")
            elif name in ("script", "style", "ul", "ol"):
                continue
            elif name == "img":
                src = node.get("src")
                if src and re.match(r"https?://", src):
                    parts.append(f"![{node.get('alt') or ''}]({src})")
                continue
            elif name == "a":
                href = node.get("href")
                if href and re.match(r"https?://", href):
                    parts.append(f"[{_inline_raw(node, in_strong, in_italic)}]({href})")
                else:
                    parts.append(_inline_raw(node, in_strong, in_italic))
            elif name in ("strong", "b", "em", "i"):
                # The recursive call detects the wrapper from node.name and
                # the current flags, so same-kind nesting adds only one pair.
                parts.append(_inline_raw(node, in_strong, in_italic))
            else:
                parts.append(_inline_raw(node, in_strong, in_italic))
    text = "".join(parts)
    if wrap_strong:
        text = "**" + text + "**"
    if wrap_italic:
        # Whitespace belongs outside the markers: CommonMark does not treat
        # "* text *" as emphasis, and our web renderer uses the same rule.
        core = text.strip()
        if core:
            start = len(text) - len(text.lstrip())
            end = len(text.rstrip())
            text = text[:start] + "_" + text[start:end] + "_" + text[end:]
    return text


def _normalize_inline(text: str) -> str:
    # collapse spaces/tabs/nbsp runs but keep \n (soft breaks) intact; only the
    # outer edges of each line are trimmed so inter-fragment spaces survive
    # (e.g. "<a>Bug Report </a>forum." must stay "Bug Report forum.")
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return "\n".join(line.strip() for line in text.split("\n"))


def _icon(el: Tag | None, selector: str) -> str | None:
    """Absolute (http/https) image URL from the first matching <img>, if any."""
    if el is None:
        return None
    img = el.select_one(selector)
    if img is None:
        return None
    src = img.get("src")
    if not src or not src.startswith(("http://", "https://")):
        return None
    return src


def _is_dev(el: Tag) -> bool:
    return "dev" in el.get("class", [])


# ---------------------------------------------------------------------------
# Legacy (OW1-era) structural parsing
# ---------------------------------------------------------------------------

_DEV_NOTE_RE = re.compile(r"^Developer (?:Comments?|Notes?):?\s*", re.I)

# static site boilerplate that OW1 pages repeat verbatim on every patch; it is
# chrome, not patch content, so it is dropped from structured sections (the
# modern parser never sees these paragraphs). Trailing periods are ignored so
# "…is now live on Windows PC." matches the "…is now live." phrase.
_LEGACY_BOILERPLATE = (
    "A new patch is now live",
    "Read below to learn about the latest changes",
    "To share your feedback, please post in the General Discussion forum",
    "Please note that some changes may not be documented or described in full detail",
)


def _is_boilerplate(text: str) -> bool:
    return any(text.rstrip(".").startswith(phrase) for phrase in _LEGACY_BOILERPLATE)

# strong-p/<b> markers that open a new section even though they are not heading
# elements ("PATCH HIGHLIGHTS" on 2017-01-03). Words that double as category
# markers inside sections ("General", "Competitive Play") are excluded.
_LEGACY_SECTION_MARKERS = {"PATCH HIGHLIGHTS", "PATCH INTRODUCTION"}


def _is_legacy_section_marker(text: str) -> bool:
    return text.upper().rstrip(":").strip() in _LEGACY_SECTION_MARKERS


def _dev_note(text: str) -> str | None:
    """Developer-comment paragraph text, or None when not one.

    Legacy pages use two shapes: "<strong><em>Developer Comments:</em></strong>
    <em>…</em>" and a plain "<em>Developer Comment: …</em>".
    """
    m = _DEV_NOTE_RE.match(text)
    if not m:
        return None
    return text[m.end():].strip() or None


def _lead_strong(p: Tag) -> str | None:
    """Text of a paragraph whose FIRST inline child is a <strong>/<b> marker
    (the strong may wrap a colored <span>/<font>, or be wrapped by one).

    Legacy hero/category markers are "<p><strong>Name</strong></p>"; plain
    paragraphs and dev notes (em after the strong) are excluded.
    """
    for child in p.children:
        if isinstance(child, NavigableString):
            if child.strip():
                return None  # real text before any strong: not a marker
            continue
        if isinstance(child, Tag):
            if child.name in ("strong", "b"):
                return _normalize_inline(child.get_text(" ", strip=True)) or None
            if child.name in ("font", "span"):
                strong = child.find(["strong", "b"])
                if strong is not None:
                    return _normalize_inline(strong.get_text(" ", strip=True)) or None
            return None
    return None


def _legacy_content_elements(el) -> list[Tag]:
    """Flatten unclassed container divs so the content (h1/p/h2/ul) is walked
    directly; classed chrome divs (anchor/labels/Top) stay as markers to skip."""
    out: list[Tag] = []
    for child in el.children:
        if not isinstance(child, Tag):
            continue
        if child.name == "div" and not child.get("class"):
            out.extend(_legacy_content_elements(child))
        else:
            out.append(child)
    return out


def _parse_legacy_chunk(soup: BeautifulSoup, site: str,
                        resolver: NameResolver | None) -> Patch | None:
    """Structurally parse an OW1-era patch into modern sections/heroes/blocks.

    Returns None when the page has no usable structure (caller falls back to
    the raw_text blob). The hero table decides whether a <strong> marker is a
    hero block ("Ana") or a category block ("Heroes", "New Hero: Ana").
    """
    if resolver is None:
        resolver = NameResolver()
    wrapper = soup.select_one(".PatchNotes-patch")
    if wrapper is None:
        return None
    for el in soup.select(".PatchNotesTop, .PatchNotesPagination"):
        el.decompose()

    sections: list[Section] = []
    sec: Section | None = None
    hero: HeroUpdate | None = None
    block: GenericBlock | None = None
    block_paras: list[str] = []
    pending_ability: AbilityUpdate | None = None
    seen_title = False
    for el in _legacy_content_elements(wrapper):
        if not isinstance(el, Tag):
            continue
        if el.name == "div" and el.get("class") and (
                {"anchor", "PatchNotes-labels", "PatchNotesTop"} & set(el.get("class", []))):
            continue
        if el.name in ("h1", "h2", "h3", "h4"):
            text = _text(el)
            if not text:
                continue
            if not seen_title:
                seen_title = True  # first heading is the patch title (already parsed)
                continue
            sec = Section(title=text)
            hero = block = None
            block_paras = []
            pending_ability = None
            sections.append(sec)
            continue
        if el.name == "p":
            text = _text(el)
            if not text or _is_boilerplate(text):
                continue
            dev = _dev_note(text)
            if dev is not None:
                if hero is not None:
                    hero.dev_note = dev
                elif block is not None:
                    block.dev = dev
                elif sec is not None:
                    sec.dev = dev
                continue
            lead = _lead_strong(el)
            if lead is not None:
                if _is_legacy_section_marker(lead):
                    sec = Section(title=lead)
                    hero = block = None
                    block_paras = []
                    pending_ability = None
                    sections.append(sec)
                    continue
                if sec is None:
                    sec = Section(title="")
                    sections.append(sec)
                if resolver.is_known_hero(lead, "en"):
                    hero = HeroUpdate(name_en=lead)
                    block = None
                    block_paras = []
                    pending_ability = None
                    sec.heroes.append(hero)
                else:
                    # category marker ("Heroes", "General") or featured block
                    block = GenericBlock(title=lead or None)
                    hero = None
                    block_paras = []
                    pending_ability = None
                    rest = text[len(lead):].strip()
                    if rest:  # e.g. "New Hero: Ana (Support)" followed by its intro
                        block_paras.append(rest)
                        block.body = rest
                    sec.blocks.append(block)
                continue
            # plain paragraph: ability name (2019 format, followed by its <ul>),
            # a block's body paragraph, or a section intro
            if sec is None:
                sec = Section(title="")
                sections.append(sec)
            nxt = el.find_next_sibling()
            if hero is not None and isinstance(nxt, Tag) and nxt.name == "ul":
                pending_ability = AbilityUpdate(**{f"name_{site}": text})
                hero.abilities.append(pending_ability)
            elif block is not None:
                block_paras.append(text)
                block.body = "\n\n".join(block_paras)
            else:
                sec.description = "\n\n".join(
                    [p for p in [sec.description, text] if p])
            continue
        if el.name == "b":
            # 2016-era hero markers are bare <b><a>…</a></b> elements
            text = _normalize_inline(el.get_text(" ", strip=True))
            if not text:
                continue
            if _is_legacy_section_marker(text):
                sec = Section(title=text)
                hero = block = None
                block_paras = []
                pending_ability = None
                sections.append(sec)
                continue
            if sec is None:
                sec = Section(title="")
                sections.append(sec)
            if resolver.is_known_hero(text, "en"):
                hero = HeroUpdate(name_en=text)
                block = None
                block_paras = []
                pending_ability = None
                sec.heroes.append(hero)
            else:
                block = GenericBlock(title=text or None)
                hero = None
                block_paras = []
                pending_ability = None
                sec.blocks.append(block)
            continue
        if el.name == "ul":
            if sec is None:
                sec = Section(title="")
                sections.append(sec)
            if pending_ability is not None:
                _collect_changes(el, pending_ability, site, resolver)
                pending_ability = None
            elif hero is not None:
                _parse_hero_list(el, hero, site, resolver)
            elif block is not None:
                # merge into block_paras too so a later <p> cannot clobber the
                # list lines already folded into block.body
                block_paras.append(_list_lines(el))
                block.body = "\n\n".join(block_paras)
            else:
                sec.description = "\n\n".join(
                    [p for p in [sec.description, _list_lines(el)] if p])
    if not sections:
        return None
    for s in sections:
        s.type = "hero_update" if s.heroes else "generic_update"
    return Patch(site=site, sections=sections)


def _li_flat(li: Tag) -> str:
    """Single-line text of an <li> (nested list excluded), whitespace folded."""
    text = _li_text(li)
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _li_name(li: Tag) -> str | None:
    """Single-line text of an <li> (nested list excluded), for ability names."""
    return _li_flat(li) or None


def _parse_hero_list(ul: Tag, hero: HeroUpdate, site: str,
                     resolver: NameResolver) -> None:
    """Legacy hero list: top-level <li> with nested <ul>s is an ability (its
    leaf lines become the changes; sub-heading ability names like "Primary
    Fire" are dropped); a bare <li> is a general line. An li may carry several
    sibling <ul>s (2017-04-11 Wall Ride), all of which are collected."""
    for li in ul.find_all("li", recursive=False):
        subs = li.find_all("ul", recursive=False)
        if subs:
            ability = AbilityUpdate(**{f"name_{site}": _li_name(li)})
            for sub in subs:
                _collect_changes(sub, ability, site, resolver)
            hero.abilities.append(ability)
        else:
            text = _li_flat(li)
            if text:
                hero.general.append(text)


def _is_heading_like(text: str, resolver: NameResolver) -> bool:
    """Sub-heading ability names ("Primary Fire", "Flashbang") vs real change
    lines ("Now disables the following abilities:"). Only short name-like
    fragments that resolve to a known ability are dropped — change lines with
    their own sub-details must survive."""
    if len(text) >= 40 or re.search(r"\d", text) or "." in text:
        return False
    return resolver.is_known_ability(text, "en")


def _collect_changes(ul: Tag, ability: AbilityUpdate, site: str,
                     resolver: NameResolver) -> None:
    for li in ul.find_all("li", recursive=False):
        subs = li.find_all("ul", recursive=False)
        text = _li_flat(li)
        if subs:
            # the li's own text is a real change line unless it is a known
            # sub-heading ability name (its sub-details still get collected)
            if text and not _is_heading_like(text, resolver):
                change = Change(**{f"text_{site}": text})
                _extract_numbers(change, text, site)
                ability.changes.append(change)
            for sub in subs:
                _collect_changes(sub, ability, site, resolver)
            continue
        if not text:
            continue
        change = Change(**{f"text_{site}": text})
        _extract_numbers(change, text, site)
        ability.changes.append(change)
