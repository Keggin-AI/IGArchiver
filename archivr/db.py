"""SQLite persistence for the archive.

Schema is deliberately flat and platform-neutral so Instagram and Facebook
archives share one viewer:

  sources      one row per archived page/profile
  posts        one row per archived post (caption, counts, tags, timestamps)
  media_files  one row per downloaded/recorded media item (URL + sha256 + path)
  comments     one row per comment or reply (upserted on every refresh, so
               comments that arrive after the post was archived get picked up)

The canonical identity of everything is the platform id (e.g. "ig:123456",
"fb:987654_123"), which makes re-archiving idempotent.
"""

import os
import sqlite3
import threading

from typing import Optional

DB_FILENAME = "archive.db"

_local = threading.local()


def db_path(data_dir: str) -> str:
    return os.path.join(data_dir, DB_FILENAME)


def get_conn(data_dir: str) -> sqlite3.Connection:
    """Thread-local connection so background jobs and request threads don't share cursors.

    WAL mode allows concurrent readers with one writer; busy_timeout makes
    parallel job threads wait for the write lock instead of failing with
    'database is locked' (they queue up and proceed as it frees)."""
    conn = getattr(_local, "conn", None)
    if conn is None:
        os.makedirs(data_dir, exist_ok=True)
        conn = sqlite3.connect(db_path(data_dir), timeout=60)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=60000")
        conn.execute("PRAGMA synchronous=NORMAL")
        _local.conn = conn
        _init_schema(conn)
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sources (
            id                TEXT PRIMARY KEY,   -- 'ig:<username>' | 'fb:<page_id>'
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
        """
    )
    _migrate(conn)
    conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    """In-place migrations for databases created before a given column existed."""
    mf_cols = {r[1] for r in conn.execute("PRAGMA table_info(media_files)")}
    if "verified_at" not in mf_cols:
        conn.execute("ALTER TABLE media_files ADD COLUMN verified_at TEXT")
    for col in ("poster_path", "poster_url"):
        if col not in mf_cols:
            conn.execute(f"ALTER TABLE media_files ADD COLUMN {col} TEXT")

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
    Freshly downloaded files start out verified (verified_at = now)."""
    conn.execute("DELETE FROM media_files WHERE post_id = ?", (post_id,))
    now = files[0]["archived_at"] if files else None
    conn.executemany(
        """INSERT INTO media_files (post_id, position, kind, source_url,
               local_path, sha256, size_bytes, archived_at, verified_at,
               poster_path, poster_url)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (post_id, f["position"], f["kind"], f["source_url"], f["local_path"],
             f["sha256"], f["size_bytes"], f["archived_at"],
             f["archived_at"] if f["local_path"] else None,
             f.get("poster_path"), f.get("poster_url"))
            for f in files
        ],
    )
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


def get_source(conn, source_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()