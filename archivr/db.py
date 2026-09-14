"""SQLite persistence for the archive — one database file per source.

Every archived page/profile gets its own SQLite file under data/db/:

  data/db/index.db          global index: which sources exist (sources table)
  data/db/ig_15035539545.db one per source: posts, media_files, comments,
                            comment_authors (+ a single-row sources copy)

Benefits: deleting a source is just removing its file, per-source backup/copy
is trivial, and one runaway refresh can't bloat the whole archive.

Row identity is unchanged — the platform id ("ig:123", "fb:987_123") is still
the canonical key everywhere, so the rest of the codebase looks the same. The
only visible change is that a connection is now scoped to a source:

  conn = db.get_conn(data_dir, "ig:15035539545")   # posts/comments/media
  conn = db.get_conn(data_dir)                     # the global index

Legacy migration: get_conn() auto-migrates an old single archive.db into the
per-source layout on first touch (the original file is kept as archive.db.bak).
"""

import os
import re
import shutil
import sqlite3
import threading

from typing import Optional

DB_DIRNAME = "db"
INDEX_FILENAME = "index.db"
LEGACY_DB_FILENAME = "archive.db"

_local = threading.local()


def db_dir(data_dir: str) -> str:
    return os.path.join(data_dir, DB_DIRNAME)


def db_path(data_dir: str, source_id: Optional[str] = None) -> str:
    """Filesystem path of the index DB or a source's DB."""
    if source_id is None:
        return os.path.join(db_dir(data_dir), INDEX_FILENAME)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", source_id.replace(":", ""))
    return os.path.join(db_dir(data_dir), f"{safe}.db")


def _conn_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _new_conn(path: str) -> sqlite3.Connection:
    """Open a connection with the pragmas this archive needs.

    `isolation_level = None` puts the connection in autocommit: every
    statement is its own transaction. That matters more than it looks.
    Python's default opens an implicit transaction around DML, which means a
    worker interrupted between an INSERT and the next conn.commit() — a
    cancelled job, or the watchdog skipping a stalled item, which both raise
    out of the middle of a comment walk — leaves the transaction (and the
    database's single write lock) open. ThreadPoolExecutor reuses threads, so
    that connection survives and every other worker starts failing with
    "database is locked", losing their comments. Autocommit makes that
    impossible. WAL + synchronous=NORMAL keeps it cheap, and it also means an
    interruption keeps whatever was already ingested instead of discarding an
    uncommitted batch.

    Groups that genuinely need atomicity (replace_media) open an explicit
    BEGIN IMMEDIATE transaction around themselves.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.isolation_level = None  # autocommit — never leak a write transaction
    return conn


def get_conn(data_dir: str, source_id: Optional[str] = None) -> sqlite3.Connection:
    """Thread-local connection to the global index DB (source_id=None) or to
    one source's DB. Connections are keyed by absolute path, so a thread can
    hold several at once without them clobbering each other.

    WAL mode allows concurrent readers with one writer; busy_timeout makes
    parallel job threads wait for the write lock instead of failing with
    'database is locked'."""
    path = db_path(data_dir, source_id)
    key = _conn_key(path)
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = {}
        _local.conns = conns
    conn = conns.get(key)
    if conn is None:
        conn = _new_conn(path)
        conns[key] = conn
        _init_schema(conn, source_id is None)
    return conn


def close_all() -> None:
    """Close every connection held by this thread (used by tests/scripts)."""
    conns = getattr(_local, "conns", None)
    if conns:
        for conn in conns.values():
            try:
                conn.close()
            except Exception:
                pass
        _local.conns = {}


# ---------------------------------------------------------------- schema

SOURCE_SCHEMA = """
        CREATE TABLE IF NOT EXISTS sources (
            id                TEXT PRIMARY KEY,   -- 'ig:<pk>' | 'fb:<page_id>'
            platform          TEXT NOT NULL,      -- 'instagram' | 'facebook'
            external_id       TEXT NOT NULL,      -- ig user pk / fb page id
            username          TEXT,               -- handle (ig) / page id (fb)
            name              TEXT,               -- display name
            profile_url       TEXT,
            profile_pic_url   TEXT,
            profile_pic_path  TEXT,               -- local copy of the avatar
            profile_pic_sha256 TEXT,
            meta              TEXT,               -- JSON (followers, is_private, ...)
            created_at        TEXT,
            last_refreshed    TEXT
        );
"""

FULL_SCHEMA = """
        CREATE TABLE IF NOT EXISTS posts (
            id                TEXT PRIMARY KEY,   -- 'ig:<pk>' | 'fb:<post_id>'
            source_id         TEXT NOT NULL REFERENCES sources(id),
            external_id       TEXT NOT NULL,
            permalink         TEXT,
            media_type        TEXT,               -- image | video | album | clip | ...
            caption           TEXT,
            taken_at          TEXT,               -- original publish time (ISO UTC)
            like_count        INTEGER,
            comment_count     INTEGER,
            share_count       INTEGER,            -- NULL when the platform hides it
            view_count        INTEGER,
            reactions         TEXT,               -- JSON breakdown (fb) or NULL
            tags              TEXT,               -- JSON: tagged people / pages / mentions
            meta              TEXT,               -- JSON extra metadata
            first_archived_at TEXT,
            last_refreshed    TEXT,
            UNIQUE (source_id, external_id)
        );

        CREATE TABLE IF NOT EXISTS media_files (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id     TEXT NOT NULL REFERENCES posts(id),
            position    INTEGER NOT NULL,         -- order inside the post (0 = first)
            kind        TEXT NOT NULL,            -- 'image' | 'video'
            source_url  TEXT,                     -- original CDN / instagram URL
            local_path  TEXT,                     -- path relative to data/media
            sha256      TEXT,                     -- content hash of the downloaded file
            size_bytes  INTEGER,
            archived_at TEXT,
            verified_at TEXT,                     -- last successful integrity check
            poster_path TEXT,                     -- local thumbnail for videos
            poster_url  TEXT,                     -- CDN thumbnail for videos
            UNIQUE (post_id, position)
        );

        CREATE TABLE IF NOT EXISTS comments (
            id               TEXT PRIMARY KEY,    -- 'ig:<pk>' | 'fb:<comment_id>'
            post_id          TEXT NOT NULL REFERENCES posts(id),
            external_id      TEXT NOT NULL,
            parent_external_id TEXT,              -- reply threading
            author_id        TEXT,                -- stable platform user id
            author_name      TEXT,
            author_username  TEXT,
            author_url       TEXT,
            text             TEXT,
            media_kind       TEXT,                -- 'image' | 'gif' | 'sticker' | NULL
            media_url        TEXT,                -- source URL of an image/GIF comment
            media_path       TEXT,                -- local copy, relative to data/media
            media_sha256     TEXT,
            created_at       TEXT,
            first_archived_at TEXT,
            last_refreshed   TEXT,
            UNIQUE (post_id, external_id)
        );

        CREATE TABLE IF NOT EXISTS comment_authors (
            id               TEXT PRIMARY KEY,    -- 'ig:<user_pk>' | 'fb:<user_id>'
            platform         TEXT NOT NULL,
            external_id      TEXT NOT NULL,
            current_username TEXT,
            current_name     TEXT,
            profile_url      TEXT,
            first_seen_at    TEXT,
            last_seen_at     TEXT,
            UNIQUE (platform, external_id)
        );

        CREATE INDEX IF NOT EXISTS idx_posts_source ON posts (source_id, taken_at DESC);
        CREATE INDEX IF NOT EXISTS idx_comments_post ON comments (post_id, created_at ASC);

        -- ===================== offline analysis (derived) =====================
        -- These tables hold ONLY derived analysis results. The archive and
        -- refresh paths never read or write them, and posts.tags must never
        -- be used for content tags: upsert_post overwrites that column on
        -- every refresh (and Instagram already stores tagged accounts there).

        CREATE TABLE IF NOT EXISTS post_embeddings (
            post_id          TEXT PRIMARY KEY REFERENCES posts(id),
            model            TEXT NOT NULL,
            dim              INTEGER NOT NULL,
            vec              BLOB NOT NULL,      -- float32 LE, L2-normalised
            caption_sha256   TEXT NOT NULL,      -- re-embed only on change
            analysis_version TEXT NOT NULL,
            computed_at      TEXT
        );

        CREATE TABLE IF NOT EXISTS post_tags (
            post_id          TEXT NOT NULL REFERENCES posts(id),
            tag              TEXT NOT NULL,
            kind             TEXT NOT NULL,      -- 'hashtag' | 'mention' | 'topic'
            label            TEXT,
            score            REAL,               -- cosine to centroid (NULL for hashtag/mention)
            cluster_id       INTEGER,
            analysis_version TEXT NOT NULL,
            computed_at      TEXT,
            PRIMARY KEY (post_id, kind, tag)
        );
        CREATE INDEX IF NOT EXISTS idx_post_tags_kind ON post_tags (kind, tag);
        CREATE INDEX IF NOT EXISTS idx_post_tags_post ON post_tags (post_id);

        CREATE TABLE IF NOT EXISTS post_clusters (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            analysis_version TEXT NOT NULL,
            cluster_key      TEXT NOT NULL,      -- stable signature across reruns
            label            TEXT,               -- c-TF-IDF derived
            terms            TEXT,               -- JSON: [{term, score}]
            size             INTEGER NOT NULL,
            centroid         BLOB,
            cut_height       REAL,
            updated_at       TEXT,
            UNIQUE (cluster_key, analysis_version)
        );

        CREATE TABLE IF NOT EXISTS comment_text_index (
            comment_id       TEXT PRIMARY KEY REFERENCES comments(id),
            norm_text        TEXT NOT NULL,
            text_sha256      TEXT NOT NULL,      -- guard: upsert_comment mutates text
            token_count      INTEGER NOT NULL,
            char_len         INTEGER NOT NULL,
            eligible         INTEGER NOT NULL,   -- 0 = failed a gate
            analysis_version TEXT NOT NULL,
            computed_at      TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_cti_sha  ON comment_text_index (text_sha256);
        CREATE INDEX IF NOT EXISTS idx_cti_elig ON comment_text_index (eligible, token_count);

        CREATE TABLE IF NOT EXISTS comment_clusters (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            kind             TEXT NOT NULL,      -- 'exact'|'shingle'|'charngram'|'crossencoder'|'boilerplate'
            representative   TEXT NOT NULL,      -- a real comment text, not a template
            author_count     INTEGER NOT NULL,
            comment_count    INTEGER NOT NULL,
            score_min        REAL,
            score_max        REAL,
            analysis_version TEXT NOT NULL,
            updated_at       TEXT
        );

        CREATE TABLE IF NOT EXISTS comment_cluster_members (
            cluster_id  INTEGER NOT NULL REFERENCES comment_clusters(id),
            comment_id  TEXT NOT NULL REFERENCES comments(id),
            author_id   TEXT,
            post_id     TEXT,
            score       REAL,
            PRIMARY KEY (cluster_id, comment_id)
        );
        CREATE INDEX IF NOT EXISTS idx_ccm_author ON comment_cluster_members (author_id);

        CREATE TABLE IF NOT EXISTS author_signals (
            author_id        TEXT PRIMARY KEY,
            author_name      TEXT,
            comments         INTEGER NOT NULL,
            distinct_posts   INTEGER NOT NULL,
            distinct_texts   INTEGER NOT NULL,
            dup_ratio        REAL,               -- 1 - distinct_texts/comments
            max_text_repeats INTEGER NOT NULL,
            url_comments     INTEGER NOT NULL,
            cluster_reach    INTEGER NOT NULL,
            first_seen       TEXT,
            last_seen        TEXT,
            analysis_version TEXT,
            computed_at      TEXT
        );
"""


def _init_schema(conn: sqlite3.Connection, index: bool) -> None:
    if index:
        conn.executescript(SOURCE_SCHEMA)
    else:
        # Every source DB carries the full schema (a single-row sources table
        # makes each file self-describing and keeps the helpers unchanged).
        conn.executescript(SOURCE_SCHEMA + FULL_SCHEMA)
    _migrate(conn)
    conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    """In-place migrations for databases created before a given column existed.
    Tolerates the index DB, which only carries the sources table."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "media_files" in tables:
        mf_cols = {r[1] for r in conn.execute("PRAGMA table_info(media_files)")}
        if "verified_at" not in mf_cols:
            conn.execute("ALTER TABLE media_files ADD COLUMN verified_at TEXT")
        for col in ("poster_path", "poster_url"):
            if col not in mf_cols:
                conn.execute(f"ALTER TABLE media_files ADD COLUMN {col} TEXT")

    if "comments" in tables:
        c_cols = {r[1] for r in conn.execute("PRAGMA table_info(comments)")}
        for col in ("author_id", "media_kind", "media_url", "media_path", "media_sha256"):
            if col not in c_cols:
                conn.execute(f"ALTER TABLE comments ADD COLUMN {col} TEXT")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS comment_authors (
                id               TEXT PRIMARY KEY,
                platform         TEXT NOT NULL,
                external_id      TEXT NOT NULL,
                current_username TEXT,
                current_name     TEXT,
                profile_url      TEXT,
                first_seen_at    TEXT,
                last_seen_at     TEXT,
                UNIQUE (platform, external_id)
            )""")


# ------------------------------------------------- legacy single-DB import

def _legacy_db_path(data_dir: str) -> str:
    return os.path.join(data_dir, LEGACY_DB_FILENAME)


def migrate_legacy_if_needed(data_dir: str) -> Optional[str]:
    """One-time migration from the old single archive.db to per-source files.

    Idempotent: no-ops when no legacy file exists (or it was already backed
    up). Returns a status string when a migration ran, else None."""
    legacy = _legacy_db_path(data_dir)
    backup = legacy + ".bak"
    if not os.path.exists(legacy):
        return None
    if os.path.exists(backup):
        return None  # already migrated; leftover file is just a backup

    conn = _new_conn(legacy)
    try:

        def _copy(src_table: str, dest_conn, select_sql: str, params) -> None:
            """Copy rows legacy -> per-source DB matching on shared column
            names (tolerates old DBs missing newer columns)."""
            src_cols = [r[1] for r in conn.execute(f"PRAGMA table_info({src_table})")]
            dst_cols = {r[1] for r in dest_conn.execute(f"PRAGMA table_info({src_table})")}
            cols = [c for c in src_cols if c in dst_cols]
            collist = ", ".join(cols)
            dest_conn.execute(
                f"INSERT OR REPLACE INTO {src_table} ({collist}) "
                f"SELECT {collist} FROM main.{src_table} " + select_sql, params)

        sources = conn.execute(
            "SELECT * FROM sources ORDER BY created_at").fetchall()
        for s in sources:
            sid = s["id"]
            sconn = get_conn(data_dir, sid)
            _copy("sources", sconn, "WHERE id = ?", (sid,))
            _copy("posts", sconn, "WHERE source_id = ?", (sid,))
            _copy("media_files", sconn,
                  "WHERE post_id IN (SELECT id FROM main.posts WHERE source_id = ?)",
                  (sid,))
            _copy("comments", sconn,
                  "WHERE post_id IN (SELECT id FROM main.posts WHERE source_id = ?)",
                  (sid,))
            _copy("comment_authors", sconn,
                  "WHERE id IN (SELECT DISTINCT author_id FROM main.comments "
                  "WHERE post_id IN (SELECT id FROM main.posts WHERE source_id = ?))",
                  (sid,))
            sconn.commit()
    finally:
        conn.close()
        close_all()

    shutil.move(legacy, backup)
    return f"Migrated legacy {LEGACY_DB_FILENAME} into per-source databases " \
           f"(original kept as {os.path.basename(backup)})"


# ---------- cross-source lookups (the app needs these) ----------

def list_sources(data_dir: str) -> list:
    """All archived sources from the global index, newest first."""
    conn = get_conn(data_dir, None)
    return conn.execute(
        "SELECT * FROM sources ORDER BY created_at DESC").fetchall()


def get_source(conn: sqlite3.Connection, source_id: str) -> Optional[sqlite3.Row]:
    """Look up a source. `conn` may be either a source DB connection or the
    index connection — both carry the sources table."""
    row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row is not None:
        return row
    try:
        return get_conn_from(conn, None).execute(
            "SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    except Exception:
        return None


def get_conn_from(conn: sqlite3.Connection, source_id: Optional[str]) -> sqlite3.Connection:
    """Derive the data_dir from an existing connection and open (thread-local)
    the index DB (source_id=None) or the given source's DB."""
    path = conn.execute("PRAGMA database_list").fetchall()
    dbfile = next((r[2] for r in path if r[1] == "main"), None)
    if not dbfile:
        raise ValueError("connection has no main database file")
    return get_conn(os.path.dirname(os.path.dirname(dbfile)), source_id)


def source_exists(data_dir: str, source_id: str) -> bool:
    return get_source(get_conn(data_dir, None), source_id) is not None


def delete_source(data_dir: str, source_id: str) -> None:
    """Remove a source everywhere: drop its DB file, then drop the index row.
    (Media files on disk are kept — the archive folder is the durable copy.)"""
    iconn = get_conn(data_dir, None)
    iconn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    iconn.commit()
    path = db_path(data_dir, source_id)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


# ---------- generic upsert helpers ----------

def upsert_source(conn, row: dict) -> None:
    conn.execute(
        """INSERT INTO sources (id, platform, external_id, username, name,
               profile_url, profile_pic_url, profile_pic_path, profile_pic_sha256,
               meta, created_at, last_refreshed)
           VALUES (:id, :platform, :external_id, :username, :name,
               :profile_url, :profile_pic_url, :profile_pic_path, :profile_pic_sha256,
               :meta, :created_at, :last_refreshed)
           ON CONFLICT(id) DO UPDATE SET
               external_id = excluded.external_id,
               username    = excluded.username,
               name        = excluded.name,
               profile_url = excluded.profile_url,
               profile_pic_url = excluded.profile_pic_url,
               profile_pic_path = excluded.profile_pic_path,
               profile_pic_sha256 = excluded.profile_pic_sha256,
               meta        = excluded.meta,
               last_refreshed = excluded.last_refreshed""",
        row,
    )
    conn.commit()
    # Mirror into the global index so the app can list sources without
    # opening every per-source file. Best-effort: index failures must not
    # break archiving.
    try:
        iconn = get_conn_from(conn, None)
        iconn.execute(
            """INSERT INTO sources (id, platform, external_id, username, name,
                   profile_url, profile_pic_url, profile_pic_path,
                   profile_pic_sha256, meta, created_at, last_refreshed)
               VALUES (:id, :platform, :external_id, :username, :name,
                   :profile_url, :profile_pic_url, :profile_pic_path,
                   :profile_pic_sha256, :meta, :created_at, :last_refreshed)
               ON CONFLICT(id) DO UPDATE SET
                   external_id = excluded.external_id,
                   username    = excluded.username,
                   name        = excluded.name,
                   profile_url = excluded.profile_url,
                   profile_pic_url = excluded.profile_pic_url,
                   profile_pic_path = excluded.profile_pic_path,
                   profile_pic_sha256 = excluded.profile_pic_sha256,
                   meta        = excluded.meta,
                   last_refreshed = excluded.last_refreshed""",
            row,
        )
        iconn.commit()
    except Exception:
        pass


def upsert_post(conn, row: dict) -> None:
    conn.execute(
        """INSERT INTO posts (id, source_id, external_id, permalink, media_type,
               caption, taken_at, like_count, comment_count, share_count, view_count,
               reactions, tags, meta, first_archived_at, last_refreshed)
           VALUES (:id, :source_id, :external_id, :permalink, :media_type,
               :caption, :taken_at, :like_count, :comment_count, :share_count, :view_count,
               :reactions, :tags, :meta, :first_archived_at, :last_refreshed)
           ON CONFLICT(id) DO UPDATE SET
               permalink     = excluded.permalink,
               media_type    = excluded.media_type,
               caption       = excluded.caption,
               taken_at      = excluded.taken_at,
               like_count    = excluded.like_count,
               comment_count = excluded.comment_count,
               share_count   = excluded.share_count,
               view_count    = excluded.view_count,
               reactions     = excluded.reactions,
               tags          = excluded.tags,
               meta          = excluded.meta,
               last_refreshed = excluded.last_refreshed""",
        row,
    )
    conn.commit()


def replace_media(conn, post_id: str, files: list) -> None:
    """Replace the media-file rows of a post (idempotent re-archive).
    Freshly downloaded files start out verified (verified_at = now).

    This is the one write group that needs all-or-nothing semantics (a
    delete followed by inserts), so it opens an explicit IMMEDIATE write
    transaction — connections run in autocommit (see _new_conn)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM media_files WHERE post_id = ?", (post_id,))
        conn.executemany(
            """INSERT INTO media_files (post_id, position, kind, source_url,
                   local_path, sha256, size_bytes, archived_at, verified_at,
                   poster_path, poster_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (post_id, f["position"], f["kind"], f["source_url"],
                 f["local_path"], f["sha256"], f["size_bytes"],
                 f["archived_at"],
                 f["archived_at"] if f["local_path"] else None,
                 f.get("poster_path"), f.get("poster_url"))
                for f in files
            ],
        )
    except Exception:
        conn.rollback()
        raise
    conn.commit()


def upsert_comment_author(conn, platform: str, external_id: str,
                          username, name, profile_url, now: str) -> None:
    """Track comment authors separately from comments: one row per platform
    user, carrying their CURRENT handle. When a user renames, the existing row
    is updated (history of the old handle is intentionally not kept)."""
    if not external_id:
        return
    author_id = f"{platform}:{external_id}"
    conn.execute(
        """INSERT INTO comment_authors (id, platform, external_id,
               current_username, current_name, profile_url,
               first_seen_at, last_seen_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               current_username = excluded.current_username,
               current_name     = excluded.current_name,
               profile_url      = excluded.profile_url,
               last_seen_at     = excluded.last_seen_at""",
        (author_id, platform, str(external_id), username, name, profile_url,
         now, now),
    )


def upsert_comment(conn, row: dict) -> bool:
    """Returns True when the comment is new to the archive. first_archived_at
    is intentionally NOT updated on conflict: a comment discovered on a later
    refresh keeps its original discovery time. Author fields (and media
    attachments) are refreshed on every sighting so handle changes propagate."""
    is_new = conn.execute(
        "SELECT 1 FROM comments WHERE id = ?", (row["id"],)
    ).fetchone() is None
    conn.execute(
        """INSERT INTO comments (id, post_id, external_id, parent_external_id,
               author_id, author_name, author_username, author_url, text,
               media_kind, media_url, media_path, media_sha256, created_at,
               first_archived_at, last_refreshed)
           VALUES (:id, :post_id, :external_id, :parent_external_id,
               :author_id, :author_name, :author_username, :author_url, :text,
               :media_kind, :media_url, :media_path, :media_sha256, :created_at,
               :first_archived_at, :last_refreshed)
           ON CONFLICT(id) DO UPDATE SET
               post_id           = excluded.post_id,
               parent_external_id = excluded.parent_external_id,
               author_id         = excluded.author_id,
               author_name       = excluded.author_name,
               author_username   = excluded.author_username,
               author_url        = excluded.author_url,
               text              = excluded.text,
               media_kind        = excluded.media_kind,
               media_url         = excluded.media_url,
               created_at        = excluded.created_at,
               last_refreshed    = excluded.last_refreshed""",
        row,
    )
    return is_new
