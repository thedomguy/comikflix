"""Thin SQLite persistence for ComikFlix metadata, settings, and progress.

Uses stdlib sqlite3 only. Swap call sites to Postgres later by replacing this module;
SQL is kept simple (no SQLite-only features beyond AUTOINCREMENT-free PKs).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import madara

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "data" / "comikflix.db"

SETTINGS_KEYS = ("readerWidth", "sortNewest", "trayOpen", "dismissedJobs", "autoScroll")
DEFAULT_AUTOSCROLL = {
    "speed": 40,  # px/sec
    "persist": "global",  # global | series | chapter
    "bySeries": {},  # slug -> speed
    "byChapter": {},  # "slug:chapter" -> speed
}
DEFAULT_SETTINGS = {
    "readerWidth": 800,
    "sortNewest": True,
    "trayOpen": True,
    "dismissedJobs": [],
    "autoScroll": dict(DEFAULT_AUTOSCROLL),
}

_local = threading.local()
_db_path: Path | None = None
_init_lock = threading.Lock()
# init_schema runs once per process (per DB path), not on every new connection: the server
# opens a fresh connection per request thread.
_schema_ready = False
_schema_lock = threading.Lock()

# Bumped after every committed write to series/chapters/pages, so readers (the /api/library
# cache in server.py) can tell in-process changes apart without querying the DB.
_write_version = 0
_version_lock = threading.Lock()


def bump() -> None:
    global _write_version
    with _version_lock:
        _write_version += 1


def write_version() -> int:
    return _write_version


def db_path() -> Path:
    global _db_path
    if _db_path is not None:
        return _db_path
    env = os.environ.get("COMIKFLIX_DB", "").strip()
    return Path(env) if env else DEFAULT_DB


def set_db_path(path: Path | str | None) -> None:
    """Override DB path (tests / CLI). Pass None to reset to env/default."""
    global _db_path, _schema_ready
    _db_path = Path(path) if path else None
    _schema_ready = False
    bump()
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        with _init_lock:
            conn = getattr(_local, "conn", None)
            if conn is None:
                conn = _connect()
                try:
                    _ensure_schema_once(conn)
                except Exception:
                    conn.close()
                    raise
                _local.conn = conn
    return conn


def _ensure_schema_once(conn: sqlite3.Connection) -> None:
    if _schema_ready:
        return
    with _schema_lock:
        if not _schema_ready:
            init_schema(conn)  # sets _schema_ready


def close_thread_conn() -> None:
    """Close this thread's connection. The server runs each request on a fresh thread,
    so without this every request leaks a connection (and its file descriptors)."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


@contextmanager
def transaction(*, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """immediate=True takes the write lock up front, so reads inside the block can't go stale
    before the write (sqlite3 otherwise only opens the transaction at the first write)."""
    conn = get_conn()
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS series (
    slug TEXT PRIMARY KEY,
    title TEXT,
    description TEXT,
    genres_json TEXT,
    author TEXT,
    artist TEXT,
    type TEXT,
    status TEXT,
    rating REAL,
    bookmarks INTEGER,
    alt_titles_json TEXT,
    cover_key TEXT,
    cover_url TEXT,
    source_url TEXT,
    remote_chapters_json TEXT,
    locked_chapters_json TEXT,
    release_json TEXT,
    release_day INTEGER,
    auto_check TEXT NOT NULL DEFAULT 'ingest',  -- off | check | ingest (background updates)
    last_checked_at TEXT,                      -- last auto-check attempt
    auto_check_error TEXT,                     -- last auto-check failure (cleared on success)
    next_check_at TEXT,                        -- when the scheduler may touch this series again
    private INTEGER NOT NULL DEFAULT 0,        -- kept in the private vault, off the normal screens
    info_updated_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chapters (
    series_slug TEXT NOT NULL,
    chapter_id TEXT NOT NULL,
    source_url TEXT,
    published_at TEXT,
    page_count INTEGER,
    status TEXT NOT NULL DEFAULT 'missing',
    size_bytes INTEGER,
    PRIMARY KEY (series_slug, chapter_id),
    UNIQUE (series_slug, chapter_id),
    FOREIGN KEY (series_slug) REFERENCES series(slug) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS pages (
    series_slug TEXT NOT NULL,
    chapter_id TEXT NOT NULL,
    page_index INTEGER NOT NULL,
    r2_key TEXT,
    public_url TEXT,
    cdn_url TEXT,
    aspect_ratio TEXT,
    alt TEXT,
    PRIMARY KEY (series_slug, chapter_id, page_index),
    UNIQUE (series_slug, chapter_id, page_index),
    FOREIGN KEY (series_slug, chapter_id)
        REFERENCES chapters(series_slug, chapter_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS progress (
    series_slug TEXT PRIMARY KEY,
    chapter TEXT,
    frac REAL,
    read_json TEXT,
    updated_at TEXT NOT NULL
);

-- every download (ingest) attempt ever, from any source (app, Jarvis via ChatGPT/Claude/...)
CREATE TABLE IF NOT EXISTS ingest_jobs (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    title TEXT,
    source TEXT NOT NULL,          -- "app", "jarvis:chatgpt", "jarvis:claude-ai", ...
    tags_json TEXT,                -- ["via:jarvis", "client:chatgpt", ...]
    start_chapter TEXT,
    latest INTEGER,
    state TEXT NOT NULL,           -- running | done | partial | cancelled | error | interrupted
    stage TEXT,
    error TEXT,
    counts_json TEXT,              -- {"done": n, "failed": n, ...} by chapter state
    failed_json TEXT,              -- failed chapter numbers
    log_json TEXT,                 -- last log lines
    started REAL NOT NULL,
    finished REAL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingest_jobs_started ON ingest_jobs(started);

-- single-user auth (see auth.py): password hash + one row per signed-in device
CREATE TABLE IF NOT EXISTS auth (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    user_agent TEXT
);

-- the user's watch list (watchlist.py): their status/rating/notes plus a metadata copy
CREATE TABLE IF NOT EXISTS watchlist (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL,              -- the user's: reading | plan | completed
    rating INTEGER,                    -- half-stars 1-10; NULL: unrated
    notes TEXT,
    source TEXT NOT NULL,              -- asura | manual (more providers later)
    source_id TEXT,                    -- asura: series slug
    source_url TEXT,
    cover_url TEXT,
    series_status TEXT,                -- the series': ongoing | hiatus | completed | dropped | NULL
    type TEXT,
    author TEXT,
    artist TEXT,
    description TEXT,
    genres_json TEXT,
    alt_titles_json TEXT,
    chapters_total INTEGER,            -- chapters out on the source, when known
    metadata_at TEXT,                  -- last metadata copy/refresh
    status_at TEXT NOT NULL,           -- last change of the user's status
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source, source_id)
);

CREATE INDEX IF NOT EXISTS idx_chapters_series ON chapters(series_slug);
CREATE INDEX IF NOT EXISTS idx_pages_chapter ON pages(series_slug, chapter_id);

-- Canonical comic identity, additive and alongside `series` (which stays the keying table for
-- chapters/pages/progress/watchlist). One comic can have several source mappings (one per
-- provider); `primary_slug` is whichever one is currently backing reading. See providers/switch.py.
CREATE TABLE IF NOT EXISTS comics (
    id TEXT PRIMARY KEY,
    primary_slug TEXT,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comic_sources (
    id TEXT PRIMARY KEY,
    comic_id TEXT NOT NULL REFERENCES comics(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    provider_series_id TEXT NOT NULL,
    series_slug TEXT,
    url TEXT,
    language TEXT,
    chapter_count INTEGER,
    availability TEXT NOT NULL DEFAULT 'unknown',
    is_active INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (provider, provider_series_id)
);
CREATE INDEX IF NOT EXISTS idx_comic_sources_comic ON comic_sources(comic_id);
CREATE INDEX IF NOT EXISTS idx_comic_sources_slug ON comic_sources(series_slug);
"""


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Additive migrations for existing DBs (CREATE IF NOT EXISTS won't alter)."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(pages)")}
    if "cdn_url" not in cols:
        conn.execute("ALTER TABLE pages ADD COLUMN cdn_url TEXT")
    # read_at: last time progress came from actually reading in the app. updated_at also
    # moves for imports (Jarvis/ChatGPT); reading order ("Continue Reading") uses read_at.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(progress)")}
    if "read_at" not in cols:
        conn.execute("ALTER TABLE progress ADD COLUMN read_at TEXT")
    # status_manual: the status was set by hand (app/Jarvis), so source refreshes keep it.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(series)")}
    if "status_manual" not in cols:
        conn.execute("ALTER TABLE series ADD COLUMN status_manual INTEGER NOT NULL DEFAULT 0")
    # release_day: the weekday chapters come out (0=Mon … 6=Sun), set by hand. It replaced
    # release_date, a one-off date that went stale with every new chapter (README: Assumptions).
    if "release_day" not in cols:
        conn.execute("ALTER TABLE series ADD COLUMN release_day INTEGER")
    if "release_date" in cols:
        conn.execute(
            "UPDATE series SET release_day = (CAST(strftime('%w', release_date) AS INTEGER) + 6) % 7 "
            "WHERE release_date IS NOT NULL"
        )
        conn.execute("ALTER TABLE series DROP COLUMN release_date")
    # auto_check: background update mode — off | check (metadata only) | ingest (default).
    if "auto_check" not in cols:
        conn.execute("ALTER TABLE series ADD COLUMN auto_check TEXT NOT NULL DEFAULT 'ingest'")
    if "last_checked_at" not in cols:
        conn.execute("ALTER TABLE series ADD COLUMN last_checked_at TEXT")
    if "auto_check_error" not in cols:
        conn.execute("ALTER TABLE series ADD COLUMN auto_check_error TEXT")
    if "next_check_at" not in cols:
        conn.execute("ALTER TABLE series ADD COLUMN next_check_at TEXT")
    # private: the series lives in the vault (More → Private), hidden from Home/Library/etc.
    if "private" not in cols:
        conn.execute("ALTER TABLE series ADD COLUMN private INTEGER NOT NULL DEFAULT 0")


def init_schema(conn: sqlite3.Connection | None = None) -> None:
    global _schema_ready
    c = conn or get_conn()
    c.executescript(SCHEMA_SQL)
    _ensure_columns(c)
    c.commit()
    _schema_ready = True


def _dumps(obj: Any) -> str | None:
    if obj is None:
        return None
    return json.dumps(obj, ensure_ascii=False)


def _loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


# ---- settings ----

def get_settings() -> dict:
    rows = get_conn().execute("SELECT key, value_json FROM settings").fetchall()
    out = {**DEFAULT_SETTINGS, "autoScroll": dict(DEFAULT_AUTOSCROLL)}
    for row in rows:
        if row["key"] not in SETTINGS_KEYS:
            continue
        if row["key"] == "autoScroll":
            out["autoScroll"] = _normalize_autoscroll(_loads(row["value_json"], {}))
        else:
            out[row["key"]] = _loads(row["value_json"], out[row["key"]])
    return out


def _normalize_autoscroll(raw) -> dict:
    out = {
        "speed": DEFAULT_AUTOSCROLL["speed"],
        "persist": DEFAULT_AUTOSCROLL["persist"],
        "bySeries": {},
        "byChapter": {},
    }
    if not isinstance(raw, dict):
        return out
    try:
        speed = float(raw.get("speed", out["speed"]))
        out["speed"] = int(max(10, min(1000, speed)))
    except (TypeError, ValueError):
        pass
    persist = str(raw.get("persist") or out["persist"]).lower()
    if persist in ("global", "series", "chapter"):
        out["persist"] = persist
    for key, dest in (("bySeries", "bySeries"), ("byChapter", "byChapter")):
        src = raw.get(key)
        if not isinstance(src, dict):
            continue
        cleaned = {}
        for k, v in src.items():
            try:
                cleaned[str(k)] = int(max(10, min(1000, float(v))))
            except (TypeError, ValueError):
                continue
        out[dest] = cleaned
    return out


def put_settings(data: dict) -> dict:
    cur = get_settings()
    blob = dict(DEFAULT_SETTINGS)
    blob["autoScroll"] = _normalize_autoscroll(cur.get("autoScroll"))
    if "readerWidth" in data:
        try:
            w = float(data["readerWidth"])
            blob["readerWidth"] = int(max(400, min(1400, w)))
        except (TypeError, ValueError):
            pass
    if "sortNewest" in data:
        blob["sortNewest"] = bool(data["sortNewest"])
    if "trayOpen" in data:
        blob["trayOpen"] = bool(data["trayOpen"])
    if "dismissedJobs" in data:
        jobs = data["dismissedJobs"]
        if isinstance(jobs, list):
            blob["dismissedJobs"] = [str(x) for x in jobs][-200:]
    if "autoScroll" in data:
        blob["autoScroll"] = _normalize_autoscroll(data.get("autoScroll"))
    with transaction() as conn:
        for key in SETTINGS_KEYS:
            conn.execute(
                "INSERT INTO settings(key, value_json) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                (key, _dumps(blob[key])),
            )
    return get_settings()


# ---- progress ----

def get_progress() -> dict[str, dict]:
    rows = get_conn().execute(
        "SELECT series_slug, chapter, frac, read_json, updated_at, read_at FROM progress"
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        # Frontend expects `at` (ms epoch-ish); store updated_at as ISO and also expose at.
        at = None
        try:
            at = int(datetime.fromisoformat(row["updated_at"]).timestamp() * 1000)
        except (TypeError, ValueError):
            at = None
        read_at = None
        try:
            read_at = int(datetime.fromisoformat(row["read_at"]).timestamp() * 1000) if row["read_at"] else None
        except (TypeError, ValueError):
            read_at = None
        out[row["series_slug"]] = {
            "chapter": row["chapter"],
            "frac": row["frac"] if row["frac"] is not None else 0,
            "read": _loads(row["read_json"], []),
            "at": at,
            "read_at": read_at,  # last read in the app (None: progress only ever imported)
        }
    return out


def put_progress_slug(slug: str, data: dict, *, reading: bool = True) -> dict:
    """reading=False for imports (Jarvis/ChatGPT): progress changes, read_at doesn't."""
    slug = str(slug)
    chapter = data.get("chapter")
    frac = data.get("frac", 0)
    try:
        frac = float(frac) if frac is not None else 0.0
    except (TypeError, ValueError):
        frac = 0.0
    read = data.get("read") or []
    if not isinstance(read, list):
        read = []
    at = data.get("at")
    if at is not None:
        try:
            updated = datetime.fromtimestamp(float(at) / 1000.0, timezone.utc).isoformat()
        except (TypeError, ValueError, OSError):
            updated = _now()
    else:
        updated = _now()
    read_at = updated if reading else None
    with transaction(immediate=True) as conn:
        if reading:
            # The app only ever adds to the read list, so a tab holding an old copy must not
            # shrink it. Imports (Jarvis) replace it: that is how chapters get marked unread.
            row = conn.execute(
                "SELECT chapter, frac, read_json, updated_at FROM progress WHERE series_slug = ?", (slug,)
            ).fetchone()
            if row:
                have = [str(c) for c in read]
                seen = set(have)
                read = have + [c for c in _loads(row["read_json"], []) if str(c) not in seen]
                # A write older than what's stored (a phone flushing an offline session, a tab
                # left open) keeps the newer position; only its read chapters are merged in.
                if _older(updated, row["updated_at"]):
                    chapter, frac, updated = row["chapter"], row["frac"], row["updated_at"]
        conn.execute(
            "INSERT INTO progress(series_slug, chapter, frac, read_json, updated_at, read_at) "
            "VALUES(?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(series_slug) DO UPDATE SET "
            "chapter = excluded.chapter, frac = excluded.frac, "
            "read_json = excluded.read_json, updated_at = excluded.updated_at, "
            "read_at = COALESCE(MAX(excluded.read_at, progress.read_at), excluded.read_at, progress.read_at)",
            (slug, None if chapter is None else str(chapter), frac, _dumps(read), updated, read_at),
        )
    return get_progress().get(slug) or {
        "chapter": chapter,
        "frac": frac,
        "read": read,
        "at": at,
    }


def _older(a: str | None, b: str | None) -> bool:
    """True when ISO timestamp `a` is strictly before `b` (unparseable counts as not older)."""
    try:
        return datetime.fromisoformat(a) < datetime.fromisoformat(b)
    except (TypeError, ValueError):
        return False


def put_progress_all(data: dict, *, reading: bool = True) -> dict[str, dict]:
    """Replace/merge a full slug→entry map (PUT /api/progress). reading as in put_progress_slug."""
    src = data.get("progress") if isinstance(data.get("progress"), dict) else data
    if not isinstance(src, dict):
        return get_progress()
    for slug, entry in src.items():
        if isinstance(entry, dict):
            put_progress_slug(str(slug), entry, reading=reading)
    return get_progress()


# ---- series / library ----

def upsert_series(row: dict) -> None:
    now = _now()
    slug = row["slug"]
    with transaction() as conn:
        existing = conn.execute("SELECT created_at FROM series WHERE slug = ?", (slug,)).fetchone()
        created = existing["created_at"] if existing else row.get("created_at") or now
        conn.execute(
            """
            INSERT INTO series (
                slug, title, description, genres_json, author, artist, type, status,
                rating, bookmarks, alt_titles_json, cover_key, cover_url, source_url,
                remote_chapters_json, locked_chapters_json,
                info_updated_at, created_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?,
                ?, ?, ?
            )
            ON CONFLICT(slug) DO UPDATE SET
                title = excluded.title,
                description = excluded.description,
                genres_json = excluded.genres_json,
                author = excluded.author,
                artist = excluded.artist,
                type = excluded.type,
                status = CASE WHEN series.status_manual THEN series.status ELSE excluded.status END,
                rating = excluded.rating,
                bookmarks = excluded.bookmarks,
                alt_titles_json = excluded.alt_titles_json,
                cover_key = excluded.cover_key,
                cover_url = COALESCE(excluded.cover_url, series.cover_url),
                source_url = excluded.source_url,
                remote_chapters_json = excluded.remote_chapters_json,
                locked_chapters_json = excluded.locked_chapters_json,
                info_updated_at = excluded.info_updated_at,
                updated_at = excluded.updated_at
            """,
            (
                slug,
                row.get("title"),
                row.get("description"),
                _dumps(row.get("genres")),
                row.get("author"),
                row.get("artist"),
                row.get("type"),
                row.get("status"),
                row.get("rating"),
                row.get("bookmarks"),
                _dumps(row.get("alt_titles")),
                row.get("cover_key"),
                row.get("cover_url"),
                row.get("source_url"),
                _dumps(row.get("remote_chapters")),
                _dumps(row.get("locked_chapters")),
                row.get("info_updated_at"),
                created,
                row.get("updated_at") or now,
            ),
        )
        _ensure_comic(conn, slug, row.get("title") or slug)
    bump()


# ---- canonical comic identity (additive; series/chapters/pages/progress/watchlist still key
# off series.slug as before) ----

_SOURCE_PREFIXES = (
    ("mgeko-", "mgeko"), ("mangadex-", "mangadex"), ("comick-", "comick"), ("custom-", "custom"),
    *((f"{site}-", site) for site in madara.SITES),  # private sources
)


def provider_for_slug(slug: str) -> str:
    low = (slug or "").lower()
    for prefix, name in _SOURCE_PREFIXES:
        if low.startswith(prefix):
            return name
    return "asura"


def _ensure_comic(conn: sqlite3.Connection, slug: str, title: str) -> str:
    """Idempotent: make sure `slug` has a comics row + an active comic_sources row. Called from
    inside upsert_series's transaction, so every series ever written gets one lazily — plus an
    explicit one-time backfill_comic_identities() at startup for series already in the DB."""
    now = _now()
    row = conn.execute(
        "SELECT comic_id FROM comic_sources WHERE series_slug = ?", (slug,)
    ).fetchone()
    if row:
        comic_id = row["comic_id"]
        conn.execute("UPDATE comics SET title = ?, updated_at = ? WHERE id = ? AND primary_slug = ?",
                     (title, now, comic_id, slug))
        conn.execute(
            "UPDATE comic_sources SET updated_at = ? WHERE comic_id = ? AND series_slug = ?",
            (now, comic_id, slug),
        )
        return comic_id
    comic_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO comics (id, primary_slug, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (comic_id, slug, title, now, now),
    )
    provider = provider_for_slug(slug)
    provider_series_id = slug[len(provider) + 1:] if provider != "asura" and "-" in slug else slug
    conn.execute(
        """
        INSERT INTO comic_sources (
            id, comic_id, provider, provider_series_id, series_slug, availability,
            is_active, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'available', 1, ?, ?)
        ON CONFLICT(provider, provider_series_id) DO UPDATE SET
            comic_id = excluded.comic_id, series_slug = excluded.series_slug,
            is_active = 1, updated_at = excluded.updated_at
        """,
        (uuid.uuid4().hex, comic_id, provider, provider_series_id, slug, now, now),
    )
    return comic_id


def backfill_comic_identities() -> int:
    """Idempotent startup pass: every series without a comic yet gets one, and comics none of
    whose sources is in the library any more (left behind by slug moves before move_series
    carried identities along) are dropped. Returns how many were created."""
    with transaction() as conn:
        conn.execute(
            "DELETE FROM comics WHERE id NOT IN (SELECT s.comic_id FROM comic_sources s "
            "JOIN series ON series.slug = s.series_slug)"
        )
        slugs = [r["slug"] for r in conn.execute(
            "SELECT slug FROM series WHERE slug NOT IN (SELECT series_slug FROM comic_sources WHERE series_slug IS NOT NULL)"
        ).fetchall()]
        for slug in slugs:
            title = conn.execute("SELECT title FROM series WHERE slug = ?", (slug,)).fetchone()
            _ensure_comic(conn, slug, (title["title"] if title else None) or slug)
    return len(slugs)


def series_exists(slug: str) -> bool:
    return bool(get_conn().execute("SELECT 1 FROM series WHERE slug = ?", (slug,)).fetchone())


def _comic_row_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    sources = conn.execute(
        "SELECT * FROM comic_sources WHERE comic_id = ? ORDER BY is_active DESC, provider", (row["id"],)
    ).fetchall()
    return {
        "id": row["id"],
        "title": row["title"],
        "primary_slug": row["primary_slug"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "sources": [
            {
                "provider": s["provider"],
                "provider_series_id": s["provider_series_id"],
                "series_slug": s["series_slug"],
                "url": s["url"],
                "language": s["language"],
                "chapter_count": s["chapter_count"],
                "availability": s["availability"],
                "is_active": bool(s["is_active"]),
                "last_checked_at": s["last_checked_at"],
            }
            for s in sources
        ],
    }


def get_comic(comic_id: str) -> dict | None:
    conn = get_conn()
    row = conn.execute("SELECT * FROM comics WHERE id = ?", (comic_id,)).fetchone()
    return _comic_row_to_dict(conn, row) if row else None


def get_comic_by_slug(slug: str) -> dict | None:
    conn = get_conn()
    row = conn.execute(
        "SELECT c.* FROM comics c JOIN comic_sources s ON s.comic_id = c.id "
        "WHERE s.series_slug = ? OR c.primary_slug = ? LIMIT 1",
        (slug, slug),
    ).fetchone()
    return _comic_row_to_dict(conn, row) if row else None


def list_comics() -> list[dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM comics ORDER BY title COLLATE NOCASE").fetchall()
    return [_comic_row_to_dict(conn, r) for r in rows]


def merge_comics(keep_id: str, other_id: str) -> None:
    """Fold `other_id`'s sources into `keep_id` (used when switching sources resolves to a
    comic row that got auto-created for a series the user hadn't linked yet) and drop `other_id`."""
    if keep_id == other_id:
        return
    with transaction() as conn:
        others = conn.execute("SELECT * FROM comic_sources WHERE comic_id = ?", (other_id,)).fetchall()
        for s in others:
            dup = conn.execute(
                "SELECT id FROM comic_sources WHERE comic_id = ? AND provider = ? AND provider_series_id = ?",
                (keep_id, s["provider"], s["provider_series_id"]),
            ).fetchone()
            if dup:
                conn.execute("DELETE FROM comic_sources WHERE id = ?", (s["id"],))
            else:
                conn.execute("UPDATE comic_sources SET comic_id = ? WHERE id = ?", (keep_id, s["id"]))
        conn.execute("DELETE FROM comics WHERE id = ?", (other_id,))


def set_comic_primary(comic_id: str, slug: str) -> None:
    with transaction() as conn:
        conn.execute("UPDATE comics SET primary_slug = ?, updated_at = ? WHERE id = ?", (slug, _now(), comic_id))


def set_source_active(comic_id: str, slug: str, active: bool) -> None:
    with transaction() as conn:
        conn.execute(
            "UPDATE comic_sources SET is_active = ?, updated_at = ? WHERE comic_id = ? AND series_slug = ?",
            (1 if active else 0, _now(), comic_id, slug),
        )


def upsert_chapter(row: dict, pages: list[dict] | None = None) -> None:
    """Upsert a chapter row; with `pages`, also replace its pages in the same transaction
    (a chapter must never be marked ready without the pages that make it ready)."""
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO chapters (
                series_slug, chapter_id, source_url, published_at, page_count, status, size_bytes
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(series_slug, chapter_id) DO UPDATE SET
                source_url = excluded.source_url,
                published_at = excluded.published_at,
                page_count = excluded.page_count,
                status = excluded.status,
                size_bytes = excluded.size_bytes
            """,
            (
                row["series_slug"],
                str(row["chapter_id"]),
                row.get("source_url"),
                row.get("published_at"),
                row.get("page_count"),
                row.get("status") or "missing",
                row.get("size_bytes"),
            ),
        )
        if pages is not None:
            _replace_pages(conn, row["series_slug"], str(row["chapter_id"]), pages)
    bump()


def _replace_pages(conn: sqlite3.Connection, series_slug: str, chapter_id: str, pages: list[dict]) -> None:
    conn.execute(
        "DELETE FROM pages WHERE series_slug = ? AND chapter_id = ?",
        (series_slug, chapter_id),
    )
    conn.executemany(
        """
        INSERT INTO pages (
            series_slug, chapter_id, page_index, r2_key, public_url, cdn_url,
            aspect_ratio, alt
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                series_slug,
                chapter_id,
                int(p["page_index"]),
                p.get("r2_key"),
                p.get("public_url"),
                p.get("cdn_url"),
                p.get("aspect_ratio"),
                p.get("alt"),
            )
            for p in pages
        ],
    )



SERIES_STATUSES = ("ongoing", "completed", "hiatus", "dropped")
AUTO_CHECK_MODES = ("off", "check", "ingest")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def parse_weekday(val: Any) -> int | None:
    """0=Mon … 6=Sun from a number or a day name ('fri', 'Friday'); None or '' is no day."""
    if val is None or val == "":
        return None
    text = str(val).strip().lower()
    if text.isdigit() and int(text) < 7:
        return int(text)
    for i, name in enumerate(WEEKDAYS):
        if len(text) >= 3 and name.startswith(text):
            return i
    raise ValueError("release_day must be a weekday: 0 (Monday) to 6 (Sunday) or its name")


def parse_auto_check(val: Any) -> str:
    """off | check | ingest — background update mode for a library series."""
    mode = str(val or "").strip().lower()
    if mode not in AUTO_CHECK_MODES:
        raise ValueError(f"auto_check must be one of {', '.join(AUTO_CHECK_MODES)}")
    return mode


def patch_series(slug: str, fields: dict) -> dict | None:
    """Update editable series fields: release_day (the weekday chapters come out), status
    (set by hand it sticks through source refreshes; "auto" hands it back to the source, which
    sets it on the next refresh), auto_check (off | check | ingest), and private (vault)."""
    allowed = {}
    if "private" in fields:
        allowed["private"] = 1 if fields["private"] in (True, 1, "1", "true") else 0
    if "status" in fields:
        val = str(fields["status"] or "auto").strip().lower()
        if val == "auto":
            allowed["status_manual"] = 0
        elif val in SERIES_STATUSES:
            allowed["status"], allowed["status_manual"] = val, 1
        else:
            raise ValueError(f"status must be one of {', '.join(SERIES_STATUSES)} or auto")
    if "release_day" in fields:
        allowed["release_day"] = parse_weekday(fields["release_day"])
    if "auto_check" in fields:
        allowed["auto_check"] = parse_auto_check(fields["auto_check"])
        # Re-enable promptly: clear schedule/error so the next tick can pick it up.
        if allowed["auto_check"] != "off":
            allowed["next_check_at"] = None
            allowed["auto_check_error"] = None
    if not allowed:
        row = get_conn().execute("SELECT slug FROM series WHERE slug = ?", (slug,)).fetchone()
        return {"slug": slug} if row else None
    allowed["updated_at"] = _now()
    sets = ", ".join(f"{k} = ?" for k in allowed)
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE series SET {sets} WHERE slug = ?",
            (*allowed.values(), slug),
        )
        updated = cur.rowcount > 0
    if not updated:
        return None
    bump()
    return {"slug": slug, **{k: allowed[k] for k in allowed if k != "updated_at"}}


def record_auto_check(
    slug: str,
    *,
    next_check_at: str | None,
    error: str | None = None,
) -> None:
    """Persist scheduler outcome for a series (last attempt time, next due, optional error)."""
    with transaction() as conn:
        conn.execute(
            "UPDATE series SET last_checked_at = ?, next_check_at = ?, auto_check_error = ?, "
            "updated_at = ? WHERE slug = ?",
            (_now(), next_check_at, error, _now(), slug),
        )
    bump()


def list_series_rows() -> list[sqlite3.Row]:
    return get_conn().execute(
        "SELECT * FROM series ORDER BY title COLLATE NOCASE, slug"
    ).fetchall()


def move_series(old: str, new: str) -> None:
    """Asura moved a series to a new slug: carry everything stored under `old` over to `new`
    (merging when `new` already exists: its chapters win, read lists are combined, the newer
    progress position wins), then drop `old`."""
    with transaction() as conn:
        if old == new or not conn.execute("SELECT 1 FROM series WHERE slug = ?", (old,)).fetchone():
            return

        def copy_rows(table: str, key: str, where: str, args: tuple) -> None:
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            src = ", ".join("?" if c == key else c for c in cols)
            conn.execute(
                f"INSERT INTO {table} ({', '.join(cols)}) SELECT {src} FROM {table} WHERE {where}",
                (new, *args),
            )

        if not conn.execute("SELECT 1 FROM series WHERE slug = ?", (new,)).fetchone():
            copy_rows("series", "slug", "slug = ?", (old,))
        moving = [r[0] for r in conn.execute(
            "SELECT chapter_id FROM chapters WHERE series_slug = ? AND chapter_id NOT IN "
            "(SELECT chapter_id FROM chapters WHERE series_slug = ?)", (old, new))]
        for ch in moving:
            copy_rows("chapters", "series_slug", "series_slug = ? AND chapter_id = ?", (old, ch))
            copy_rows("pages", "series_slug", "series_slug = ? AND chapter_id = ?", (old, ch))

        p_old = conn.execute("SELECT * FROM progress WHERE series_slug = ?", (old,)).fetchone()
        p_new = conn.execute("SELECT * FROM progress WHERE series_slug = ?", (new,)).fetchone()
        if p_old and not p_new:
            conn.execute("UPDATE progress SET series_slug = ? WHERE series_slug = ?", (new, old))
        elif p_old and p_new:
            newer = p_old if (p_old["updated_at"] or "") > (p_new["updated_at"] or "") else p_new
            read = list(dict.fromkeys(_loads(p_new["read_json"], []) + _loads(p_old["read_json"], [])))
            conn.execute(
                "UPDATE progress SET chapter = ?, frac = ?, read_json = ?, updated_at = ?, read_at = ? "
                "WHERE series_slug = ?",
                (newer["chapter"], newer["frac"], _dumps(read), newer["updated_at"],
                 max(p_old["read_at"] or "", p_new["read_at"] or "") or None, new),
            )
        conn.execute("DELETE FROM progress WHERE series_slug = ?", (old,))

        row = conn.execute("SELECT value_json FROM settings WHERE key = 'autoScroll'").fetchone()
        a = _loads(row["value_json"], None) if row else None
        if isinstance(a, dict):
            by_series = a.get("bySeries") or {}
            if old in by_series:
                by_series.setdefault(new, by_series[old])
                del by_series[old]
            a["byChapter"] = {
                (f"{new}:{k.split(':', 1)[1]}" if k.startswith(old + ":") else k): v
                for k, v in (a.get("byChapter") or {}).items()
            }
            conn.execute("UPDATE settings SET value_json = ? WHERE key = 'autoScroll'", (_dumps(a),))

        _move_comic_identity(conn, old, new)

        import watchlist  # imports db; deferred to avoid the cycle

        watchlist.move(conn, old, new)
        conn.execute("DELETE FROM series WHERE slug = ?", (old,))  # cascades to its chapters/pages
    bump()


def _move_comic_identity(conn: sqlite3.Connection, old: str, new: str) -> None:
    """A slug move within one provider (Asura changed a series' id suffix): the comic's source
    row follows the series instead of a second comic being made for `new`. Moves across
    providers (switch_source) keep the old source row as an inactive mapping; switch_source
    sets the flags itself."""
    if provider_for_slug(old) != provider_for_slug(new):
        return
    src = conn.execute("SELECT id, comic_id FROM comic_sources WHERE series_slug = ?", (old,)).fetchone()
    if not src:
        return
    now = _now()
    dup = conn.execute("SELECT id, comic_id FROM comic_sources WHERE series_slug = ?", (new,)).fetchone()
    if dup:
        # `new` already had its own comic: fold it into the one with the history.
        conn.execute("UPDATE comic_sources SET comic_id = ? WHERE comic_id = ? AND id != ?",
                     (src["comic_id"], dup["comic_id"], dup["id"]))
        conn.execute("DELETE FROM comic_sources WHERE id = ?", (dup["id"],))
        if dup["comic_id"] != src["comic_id"]:
            conn.execute("DELETE FROM comics WHERE id = ?", (dup["comic_id"],))
    provider = provider_for_slug(new)
    conn.execute(
        "UPDATE comic_sources SET series_slug = ?, provider_series_id = ?, updated_at = ? WHERE id = ?",
        (new, new[len(provider) + 1:] if provider != "asura" else new, now, src["id"]),
    )
    conn.execute("UPDATE comics SET primary_slug = ?, updated_at = ? WHERE id = ? AND primary_slug = ?",
                 (new, now, src["comic_id"], old))


def list_chapters(series_slug: str) -> list[sqlite3.Row]:
    return get_conn().execute(
        "SELECT * FROM chapters WHERE series_slug = ? ORDER BY CAST(chapter_id AS REAL), chapter_id",
        (series_slug,),
    ).fetchall()


def list_pages(series_slug: str, chapter_id: str) -> list[sqlite3.Row]:
    return get_conn().execute(
        "SELECT * FROM pages WHERE series_slug = ? AND chapter_id = ? ORDER BY page_index",
        (series_slug, str(chapter_id)),
    ).fetchall()


def first_page(series_slug: str, chapter_id: str) -> sqlite3.Row | None:
    """Lowest-index page of a chapter (served by the pages primary key), or None."""
    return get_conn().execute(
        "SELECT page_index, cdn_url FROM pages WHERE series_slug = ? AND chapter_id = ? "
        "ORDER BY page_index LIMIT 1",
        (series_slug, str(chapter_id)),
    ).fetchone()


def series_count() -> int:
    row = get_conn().execute("SELECT COUNT(*) AS n FROM series").fetchone()
    return int(row["n"]) if row else 0


# ---- download history ----

def save_ingest_job(job: dict) -> None:
    """Upsert one job's summary (called by IngestManager on start, progress and finish)."""
    counts: dict[str, int] = {}
    for c in (job.get("chapters") or {}).values():
        counts[c["state"]] = counts.get(c["state"], 0) + 1
    failed = [n for n, c in (job.get("chapters") or {}).items() if c["state"] == "failed"]
    with transaction() as c:
        c.execute(
            """
            INSERT INTO ingest_jobs (id, slug, title, source, tags_json, start_chapter, latest, state,
                stage, error, counts_json, failed_json, log_json, started, finished, updated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title, state = excluded.state, stage = excluded.stage,
                error = excluded.error, counts_json = excluded.counts_json,
                failed_json = excluded.failed_json, log_json = excluded.log_json,
                finished = excluded.finished, updated = excluded.updated
            """,
            (
                job["id"], job["slug"], job.get("title"), job.get("source") or "app",
                _dumps(job.get("tags") or []), job.get("start_chapter"), job.get("latest"),
                job["state"], job.get("stage"), job.get("error"), _dumps(counts), _dumps(failed),
                _dumps((job.get("log") or [])[-30:]), job["started"], job.get("finished"),
                datetime.now(timezone.utc).timestamp(),
            ),
        )


def mark_interrupted_ingest_jobs() -> None:
    """Jobs still 'running' in the table died with the previous server process."""
    with transaction() as c:
        c.execute(
            "UPDATE ingest_jobs SET state = 'interrupted', stage = 'Server restarted', "
            "finished = COALESCE(finished, updated) WHERE state = 'running'"
        )


def list_ingest_jobs(limit: int = 500) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM ingest_jobs ORDER BY started DESC LIMIT ?", (limit,)
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = _loads(d.pop("tags_json"), [])
        d["counts"] = _loads(d.pop("counts_json"), {})
        d["failed"] = _loads(d.pop("failed_json"), [])
        d["log"] = _loads(d.pop("log_json"), [])
        out.append(d)
    return out
