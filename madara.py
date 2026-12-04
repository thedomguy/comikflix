"""Private sources: WordPress sites running the Madara manga theme (manhwaclub.net, ...).

They all share one layout: the series page carries the details, the chapter list comes from
a POST to <series>/ajax/chapters/, and each chapter page lists its images as
<img class="wp-manga-chapter-img">. Add another such site by adding a line to SITES.

Series are stored as "<site id>-<their slug>" (e.g. "manhwaclub-rooftop-sex-king"), so any
code holding a slug knows which site to ask. Every site here is a private source: a series
first added from one goes straight into the private vault (ingest.IngestManager).

"Chapter 92 raw" entries (the untranslated Korean upload that precedes the English one) are
skipped; the translated chapter is picked up by the next check once it's posted.
"""
from __future__ import annotations

import html as htmllib
import json
import re
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.parse import urlencode, urlparse

import http_util

# site id (slug prefix) -> (display name, base URL)
SITES: dict[str, tuple[str, str]] = {
    "manhwaclub": ("ManhwaClub", "https://manhwaclub.net"),
}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,120}$")
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

CHAPTER_ITEM_RE = re.compile(
    r'<li class="wp-manga-chapter[^"]*">.*?<a href="([^"]+)"[^>]*>\s*(.*?)\s*</a>'
    r'(?:.*?<span class="chapter-release-date">(.*?)</span>)?\s*</li>',
    re.S,
)
CHAPTER_IMG_RE = re.compile(r"<img\b[^>]*\bclass=\"[^\"]*wp-manga-chapter-img[^\"]*\"[^>]*>", re.S)


def _host_site(host: str) -> str | None:
    host = host.lower().removeprefix("www.")
    for site, (_, base) in SITES.items():
        if urlparse(base).hostname.removeprefix("www.") == host:
            return site
    return None


def site_of(value: str) -> str | None:
    """The SITES id a stored slug or a site URL belongs to, else None."""
    value = (value or "").strip().lower()
    if "/" in value or "." in value.split("-", 1)[0]:
        return _host_site(urlparse(value if "//" in value else "//" + value).hostname or "")
    for site in SITES:
        if value.startswith(site + "-"):
            return site
    return None


def is_madara(value: str) -> bool:
    return site_of(value) is not None


def site_name(slug: str) -> str:
    site = site_of(slug)
    return SITES[site][0] if site else "Private source"


def parse_slug(value: str) -> str:
    """A stored slug, a series URL or a chapter URL (…/manga/<x>/chapter-76/) -> "<site>-<x>"."""
    value = value.strip()
    site = site_of(value)
    if not site:
        raise ValueError("Not a link from a supported private source")
    if value.lower().startswith(site + "-"):
        slug = value[len(site) + 1:].lower()
    else:
        parts = urlparse(value if "//" in value else "//" + value).path.strip("/").split("/")
        if "manga" not in parts or parts.index("manga") + 1 >= len(parts):
            raise ValueError(f"Use a {SITES[site][0]} series or chapter link (…/manga/<name>/)")
        slug = parts[parts.index("manga") + 1].lower()
    if not SLUG_RE.match(slug):
        raise ValueError(f"Invalid {SITES[site][0]} link")
    return f"{site}-{slug}"


def resolve_private(value: str) -> str:
    """What the Private add dialog was given -> a private-source slug. Links and stored slugs
    must be from a private source; a bare name ("rooftop-sex-king") is looked up on each site."""
    value = value.strip()
    if is_madara(value):
        return parse_slug(value)
    name = value.lower()
    if "/" in name or "." in name or not SLUG_RE.match(name):
        names = ", ".join(n for n, _ in SITES.values())
        raise ValueError(f"Private only adds from private sources: paste a {names} link")
    if len(SITES) == 1:
        return f"{next(iter(SITES))}-{name}"
    for site in SITES:
        slug = f"{site}-{name}"
        try:
            if '<div class="post-title">' in _fetch(series_url(slug), timeout=15):
                return slug
        except Exception:
            continue
    raise ValueError(f"No private source has a series called {name!r}")


def chapter_from_url(value: str) -> str | None:
    """The chapter number a pasted chapter link points at (…/chapter-76/ -> "76"), if any."""
    m = re.search(r"/chapter-(\d+)(?:[-.](\d+))?/?(?:[?#]|$)", value or "")
    if not m:
        return None
    return m.group(1) + (f".{m.group(2)}" if m.group(2) else "")


def _split(slug: str) -> tuple[str, str]:
    site = site_of(slug)
    if not site:
        raise ValueError(f"not a private-source slug: {slug}")
    return site, slug[len(site) + 1:]


def series_url(slug: str) -> str:
    site, name = _split(slug)
    return f"{SITES[site][1]}/manga/{name}/"


def _fetch(url: str, *, data: dict | None = None, timeout: float = 30.0) -> str:
    body = urlencode(data).encode() if data is not None else None
    headers = {"Accept": "text/html,application/xhtml+xml,application/json"}
    if data is not None:
        headers["X-Requested-With"] = "XMLHttpRequest"
    with http_util.open_url(url, headers=headers, timeout=timeout, data=body) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _text(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment or "")
    fragment = fragment.replace("</p>", "\n\n")
    text = htmllib.unescape(re.sub(r"<[^>]+>", "", fragment))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def _field(page: str, heading: str) -> str | None:
    """The value next to a "<h5>Heading</h5>" row of the summary table."""
    m = re.search(
        r"<h5>\s*" + heading + r"\s*</h5>\s*</div>\s*<div class=\"summary-content[^\"]*\">(.*?)</div>\s*</div>",
        page, re.S | re.I,
    )
    return _text(m.group(1)) if m else None


def parse_date(value: str | None, now: datetime | None = None) -> str | None:
    """"November 27, 2026", or relative ones on fresh chapters ("2 hours ago")."""
    value = _text(value or "").lower()
    if not value:
        return None
    now = now or datetime.now(timezone.utc)
    if m := re.match(r"(\d+)\s*(sec|min|hour|day|week)s?\s+ago", value):
        unit = {"sec": "seconds", "min": "minutes", "hour": "hours", "day": "days", "week": "weeks"}[m.group(2)]
        return (now - timedelta(**{unit: int(m.group(1))})).replace(microsecond=0).isoformat()
    if m := re.match(r"([a-z]+)\.?\s+(\d{1,2}),\s*(\d{4})", value):
        month = MONTHS.get(m.group(1)[:3])
        if month:
            try:
                return datetime(int(m.group(3)), month, int(m.group(2)), tzinfo=timezone.utc).isoformat()
            except ValueError:
                return None
    return None


def _number(label: str) -> str | None:
    """"Chapter 76" -> "76"; "Chapter 10.5" -> "10.5"; raw uploads -> None (skipped)."""
    if re.search(r"\braw\b", label, re.I):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", label)
    if not m:
        return None
    n = float(m.group(1))
    return str(int(n)) if n.is_integer() else m.group(1)


def search(query: str, limit: int = 8, sites: list[str] | None = None) -> list[dict]:
    """Title search through the theme's own autocomplete endpoint, scored like mgeko.search."""
    words = re.findall(r"[a-z0-9]+", (query or "").lower())
    if not words:
        return []
    out = []
    for site in sites or list(SITES):
        name, base = SITES[site]
        raw = _fetch(f"{base}/wp-admin/admin-ajax.php", data={"action": "wp-manga-search-manga", "title": " ".join(words)})
        try:
            hits = json.loads(raw).get("data") or []
        except (ValueError, AttributeError):
            hits = []
        for h in hits if isinstance(hits, list) else []:
            url, title = h.get("url"), htmllib.unescape(h.get("title") or "")
            if not url or not title:
                continue
            try:
                slug = parse_slug(url)
            except ValueError:
                continue
            words_t = re.findall(r"[a-z0-9]+", title.lower())
            overlap = sum(1 for w in words if w in words_t) / len(words)
            ratio = SequenceMatcher(None, " ".join(words), " ".join(words_t)).ratio()
            out.append({"slug": slug, "title": title, "url": url, "source": site,
                        "score": round(0.6 * overlap + 0.4 * ratio, 3)})
    return sorted(out, key=lambda r: -r["score"])[:limit]


def fetch_series_info(slug: str) -> dict:
    """Same shape as ingest.fetch_series_info, plus a "url" on every chapter."""
    slug = parse_slug(slug)
    url = series_url(slug)
    page = _fetch(url)
    title = re.search(r'<div class="post-title">\s*<h1[^>]*>(.*?)</h1>', page, re.S)
    if not title:
        raise RuntimeError("series not found (page has no title)")
    listing = _fetch(url + "ajax/chapters/", data={})

    chapters, seen = [], set()
    items = CHAPTER_ITEM_RE.findall(listing)
    for href, label, date in items:
        number = _number(_text(label))
        if number is None or number in seen:
            continue
        seen.add(number)
        chapters.append({
            "number": number,
            "url": htmllib.unescape(href.strip()),
            "published_at": parse_date(date),
            "page_count": None,
            "locked": False,
        })
    if not chapters:
        site = SITES[_split(slug)[0]][0]
        raise RuntimeError(f"{site} only has raw (untranslated) chapters of this so far" if items
                           else f"{site} has no chapters of this series yet")
    chapters.sort(key=lambda c: float(c["number"]))

    cover = re.search(r'<meta property="og:image" content="([^"]+)"', page)
    desc = re.search(r'<div class="summary__content[^"]*">(.*?)</div>', page, re.S)
    genres = [_text(g) for g in re.findall(r'<a href="[^"]*/manga-genre/[^"]*" rel="tag">(.*?)</a>', page)]
    author = re.findall(r'<a href="[^"]*/manga-author/[^"]*" rel="tag">(.*?)</a>', page)
    artist = re.findall(r'<a href="[^"]*/manga-artist/[^"]*" rel="tag">(.*?)</a>', page)
    alts = _field(page, "Alternative") or ""
    status = (_field(page, "Status") or "").lower() or None
    kind = _field(page, "Type")
    type_names = ("Manhwa", "Manga", "Manhua", "Webtoon")
    return {
        "slug": slug,
        "moved_from": None,
        "source_url": url,
        "title": _text(title.group(1)),
        "description": _text(desc.group(1)) if desc else "",
        "alt_titles": list(dict.fromkeys(a.strip() for a in re.split(r"[/,;]", alts) if a.strip())),
        "cover_url": cover.group(1) if cover else None,
        "rating": None,
        "bookmarks": None,
        "status": "ongoing" if status in ("ongoing", "on going") else status,
        "type": kind if kind in type_names else ("Manhwa" if "Manhwa" in genres else None),
        "author": ", ".join(_text(a) for a in author) or None,
        "artist": ", ".join(_text(a) for a in artist) or None,
        "genres": [g for g in genres if g not in type_names],
        "chapters": chapters,
    }


def extract_pages(page: str) -> list[dict]:
    """Chapter images in page order, in the same form as asura.extract_pages."""
    out = []
    for tag in CHAPTER_IMG_RE.findall(page):
        src = None
        for attr in ("data-src", "data-lazy-src", "src"):  # lazy-loading themes park it in data-*
            m = re.search(r"\b" + attr + r'="\s*([^"]+?)\s*"', tag)
            if m and m.group(1).startswith("http"):
                src = htmllib.unescape(m.group(1))
                break
        if src:
            out.append({"page_index": len(out), "src": src, "aspect_ratio": None, "alt": None})
    return out


def fetch_chapter_pages(url: str, timeout: float = 30.0) -> list[dict]:
    return extract_pages(_fetch(url, timeout=timeout))
