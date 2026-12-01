"""Private-source adapter: one provider per Madara-theme site in madara.SITES (manhwaclub, ...).
Kept out of the normal federated search; the vault's add dialog searches these on their own."""
from __future__ import annotations

import madara as madara_site

from .asura import _to_series_info
from .base import ComicSourceProvider
from .types import PageInfo, ProviderCapabilities, SearchResult, SeriesInfo


class MadaraProvider(ComicSourceProvider):
    def __init__(self, site: str) -> None:
        super().__init__()
        self.name = site

    def owns_slug(self, slug: str) -> bool:
        return madara_site.site_of(slug) == self.name

    def parse_slug(self, value: str) -> str:
        return madara_site.parse_slug(value)

    def search(self, query: str, limit: int = 8) -> list[SearchResult]:
        hits = self.call(madara_site.search, query, limit, [self.name])
        return [
            SearchResult(provider=self.name, provider_id=h["slug"], title=h["title"], url=h.get("url"),
                         score=h.get("score", 0.0))
            for h in hits
        ]

    def get_series(self, provider_id: str) -> SeriesInfo:
        return _to_series_info(self.name, self.call(madara_site.fetch_series_info, provider_id))

    def get_chapter_pages(self, provider_id: str, chapter_id: str) -> list[PageInfo]:
        import ingest  # stored chapter links live in the DB (ingest._chapter_source_url)

        def run():
            return ingest._extract_pages(provider_id, ingest._chapter_source_url(provider_id, chapter_id))

        return [
            PageInfo(page_index=p["page_index"], src=p["src"], aspect_ratio=p.get("aspect_ratio"), alt=p.get("alt"))
            for p in self.call(run)
        ]

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            can_search=True, can_read_pages=True, can_check_updates=True,
            requires_image_proxy=False, languages=["en"],
            rate_limit_notes="Polite scraping only; see auto_check.py's per-provider pacing.",
            terms_url=None, status="available",
            notes=f"Private source ({madara_site.SITES[self.name][0]}): Madara WordPress theme, "
                  "read from its public series/chapter pages. New series go to the private vault.",
        )
