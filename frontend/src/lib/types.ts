// Shapes returned by the Python API (server.py). Keep in sync with scan_library etc.

export interface Chapter {
  id: string; // chapter number as text, e.g. "52" or "12.5"
  page_count: number;
  date: string | null; // ISO publish date on the source
  /** ms epoch of `date` (0: none), computed once in fixLibrary (lib/library.tsx). */
  ts?: number;
  // No longer sent by /api/library (kept optional for older servers; don't read them).
  size?: number;
  source_url?: string | null;
  status?: string;
  pages?: Page[];
}

export interface Page {
  src: string;
  aspect?: string | null;
}

/** When the next chapter is due (server.next_release). Every series is assumed weekly. */
export interface ReleaseForecast {
  release_day: number; // 0=Mon … 6=Sun: the one set by hand, else the latest chapter's weekday
  last_published: string;
  next_expected: string; // YYYY-MM-DD (server's local day)
}

export type SeriesSource = "asura" | "mgeko" | "mangadex" | "custom" | "manhwaclub";

export interface Series {
  slug: string;
  title: string;
  description: string | null;
  genres: string[];
  status: string | null; // ongoing | completed | hiatus | ...
  status_manual?: boolean; // set by hand (app/Jarvis): source refreshes keep it
  source?: SeriesSource; // where chapters are read from
  author: string | null;
  artist: string | null;
  type: string | null; // manhwa | manga | manhua
  rating: number | null;
  alt_titles: string[];
  next_release: ReleaseForecast | null;
  release_day: number | null; // set by hand, 0=Mon … 6=Sun
  /** Background updates: off | check (metadata only) | ingest (default). */
  auto_check?: "off" | "check" | "ingest";
  last_checked_at?: string | null; // ISO; last auto-check attempt
  auto_check_error?: string | null;
  private?: boolean; // in the private vault (More → Private), hidden from the normal screens
  remote_total: number | null; // chapters on the source (incl. not fetched)
  source_url: string | null;
  poster: string | null;
  backdrop: string | null;
  size: number;
  page_total: number;
  chapters: Chapter[]; // ascending
  /** Chapters the source lists but never fetched, size unknown: offered as "Click to add". */
  pending?: { id: string; date: string | null }[];
}

export interface Progress {
  chapter: string;
  frac: number;
  read: string[];
  at: number; // ms epoch: last change from anywhere (sync)
  readAt: number | null; // ms epoch: last read in the app; null if only imported (Jarvis)
}

export interface CatalogHit {
  slug: string;
  title: string;
  url: string;
  score: number;
  source?: "asura" | "mgeko";
}

export interface IngestJob {
  id: string;
  slug: string;
  title: string | null;
  state: "running" | "done" | "partial" | "cancelled" | "error" | "interrupted";
  stage: string | null;
  error: string | null;
  start_chapter: string;
  latest: number | null;
  started: number;
  finished: number | null;
  moved_from?: string; // the series' old slug when the source moved it during this job
  [k: string]: unknown;
}

/** The user's own status for a watch list entry (not the series' publishing status). */
export type WatchStatus = "reading" | "plan" | "completed";

/** A watch list entry (watchlist.py): the user's record of a series, downloaded or not. */
export interface WatchEntry {
  id: string;
  title: string;
  status: WatchStatus;
  rating: number | null; // stars 0.5-5 in half steps
  notes: string | null;
  source: "asura" | "manual";
  asura_slug: string | null;
  in_library: boolean;
  source_url: string | null;
  cover_url: string | null;
  series_status: "ongoing" | "hiatus" | "completed" | "dropped" | null;
  type: string | null;
  author: string | null;
  artist: string | null;
  description: string | null;
  genres: string[];
  alt_titles: string[];
  chapters_total: number | null;
  progress: { chapter: string | null; read_count: number; read_at: number | null } | null;
  suggestion: { status: WatchStatus; reason: string } | null;
  status_at: string;
  metadata_at: string | null;
  created_at: string;
  updated_at: string;
}
