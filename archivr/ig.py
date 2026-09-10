"""Instagram archiver built on instagrapi.

Login is done once from the web UI and the session cookies are persisted to
data/sessions/ig_session.json — the password itself is never stored. All
subsequent runs reuse the session (re-logging-in only when it expires).

The archiver is intentionally idempotent: archiving the same page twice never
duplicates rows, and every refresh upserts comments so ones that arrived after
the original archive are picked up.
"""

import hashlib
import json
import os
import shutil

from datetime import datetime, timezone
from typing import Callable, List, Optional

from instagrapi import Client
from instagrapi.exceptions import LoginRequired

from . import db
from . import integrity

ProgressFn = Callable[[float, str], None]
NOOP: ProgressFn = lambda pct, msg: None

SESSION_FILENAME = "ig_session.json"

IMAGE, VIDEO, ALBUM = 1, 2, 8


class IgError(Exception):
    """User-facing error that can be shown directly in the web UI."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _s(v) -> Optional[str]:
    """Coerce instagrapi values to plain strings for SQLite.

    instagrapi returns pydantic HttpUrl objects for URLs (profile_pic_url,
    video_url, thumbnail_url, ...); binding one raises
    "Error binding parameter - probably unsupported type". None passes through.
    """
    return None if v is None else str(v)


def _a(obj, name: str, default=None):
    """getattr that never raises: instagrapi model fields change between
    versions (e.g. Media.mentions was removed in 2.4.x), and a missing field
    should mean "skip it", not a crashed archive run."""
    return getattr(obj, name, default)


def _safe_dir(name: str) -> str:
    """Make an id safe to use as a Windows directory name: ':' (present in
    our 'ig:123' ids) is reserved on NTFS and makes makedirs fail."""
    return name.replace(":", "_")


class InstagramArchiver:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.session_path = os.path.join(data_dir, "sessions", SESSION_FILENAME)
        self.media_dir = os.path.join(data_dir, "media")
        os.makedirs(os.path.dirname(self.session_path), exist_ok=True)
        os.makedirs(self.media_dir, exist_ok=True)

        self.client = Client()
        self.client.delay_range = [1, 3]  # be polite to instagram's rate limiter
        if os.path.exists(self.session_path):
            try:
                self.client.load_settings(self.session_path)
            except Exception:  # corrupted/legacy session file -> ignore, re-login
                pass

    # ---------------- session ----------------

    def _guest_client(self) -> Client:
        """An anonymous client for public pages (no session needed)."""
        c = Client()
        c.delay_range = [1, 3]
        return c

    def _pick_client(self, guest: bool) -> Client:
        if not guest and self.is_logged_in():
            return self.client
        return self._guest_client()

    def _get_active(self) -> Client:
        """The client currently used for this archive run (session or guest)."""
        return getattr(self, "_active", None) or self.client

    def is_logged_in(self) -> bool:
        if not os.path.exists(self.session_path):
            return False
        try:
            return bool(self.client.user_id)
        except Exception:
            return False

    def session_user(self) -> Optional[str]:
        try:
            return self.client.username
        except Exception:
            return None

    def login(self, username: str, password: str) -> str:
        try:
            self.client.login(username, password)
        except Exception as e:
            raise IgError(f"Instagram login failed: {e}") from e
        try:
            self.client.dump_settings(self.session_path)
        except Exception as e:
            raise IgError(f"Login OK but could not save session: {e}") from e
        return self.session_user() or username

    def _ensure_session(self) -> None:
        if not self.is_logged_in():
            raise IgError("Not logged in to Instagram \u2014 add credentials in Settings first.")
        try:
            # force a cheap authenticated call to detect an expired session
            self.client.account_info()
        except LoginRequired as e:
            raise IgError(
                "Instagram session expired. Open Settings and log in again."
            ) from e
        except Exception:
            pass  # network hiccup etc.; let the real work surface errors

    # ---------------- archiving ----------------

    def archive_user(self, username: str, amount: int, progress: ProgressFn = NOOP,
                     guest: bool = False) -> dict:
        # Decide the client up front: a logged-in session when available,
        # otherwise guest mode (works for public pages only).
        if not guest and self.is_logged_in():
            self._active = self.client
            if not guest:
                try:
                    self.client.account_info()
                except LoginRequired as e:
                    raise IgError(
                        "Instagram session expired. Open Settings and log in again."
                    ) from e
        else:
            self._active = self._guest_client()
        cl = self._active

        progress(2, f"Looking up @{username}\u2026")
        try:
            user_id = cl.user_id_from_username(username)
            user = cl.user_info(user_id)
        except Exception as e:
            msg = str(e)
            if guest or not self.is_logged_in():
                hint = (" (guest mode: only public pages can be archived "
                        "without logging in)")
            else:
                hint = ""
            raise IgError(f"Could not load profile @{username}: {msg}{hint}") from e

        source_id = f"ig:{str(user_id)}"
        self._save_source(source_id, user)
        progress(6, f"Profile @{username} loaded \u2014 fetching posts\u2026")

        try:
            medias = cl.user_medias(user_id, amount)
        except Exception as e:
            raise IgError(f"Could not fetch posts for @{username}: {e}") from e

        total = len(medias)
        if total == 0:
            progress(100, f"No posts found for @{username}")
            return {"source_id": source_id, "posts": 0, "new_comments": 0}

        new_posts = 0
        skipped = 0
        for i, m in enumerate(medias):
            pct = 6 + 84.0 * (i + 1) / total
            progress(pct, f"Archiving post {i + 1}/{total}")
            try:
                if self._archive_post(source_id, m, download=True):
                    new_posts += 1
            except Exception as e:
                # one malformed/deleted post should not abort the whole archive
                skipped += 1
                progress(pct, f"Post {i + 1}/{total} failed ({str(e)[:80]}) \u2014 skipping")

        conn = db.get_conn(self.data_dir)
        conn.execute(
            "UPDATE sources SET last_refreshed = ? WHERE id = ?",
            (_utcnow(), source_id),
        )
        conn.commit()
        progress(100, f"Archived {total - skipped}/{total} posts for @{username}"
                 + (f" ({skipped} skipped)" if skipped else ""))
        return {"source_id": source_id, "posts": total - skipped, "new_posts": new_posts}

    def refresh_user(self, source_id: str, progress: ProgressFn = NOOP) -> dict:
        conn = db.get_conn(self.data_dir)
        source = db.get_source(conn, source_id)
        if source is None or source["platform"] != "instagram":
            raise IgError("Source not found")

        # Reuse a saved session when we have one; fall back to guest mode
        # otherwise (public pages only).
        if self.is_logged_in():
            cl = self.client
            try:
                cl.account_info()
            except LoginRequired as e:
                raise IgError(
                    "Instagram session expired. Open Settings and log in again."
                ) from e
        else:
            cl = self._guest_client()
        self._active = cl

        progress(2, "Fetching newest posts\u2026")
        try:
            user_id = int(source["external_id"])
            medias = cl.user_medias(user_id, 25)
        except Exception as e:
            raise IgError(f"Could not fetch latest posts: {e}") from e

        for i, m in enumerate(medias):
            progress(2 + 20.0 * (i + 1) / max(len(medias), 1),
                     f"Refreshing post {i + 1}/{len(medias)}")
            self._archive_post(source_id, m, download=True)

        # Retroactive pass: every post already in the archive gets its comments
        # (and counts) refreshed, so comments left after the original archive
        # are picked up.
        rows = conn.execute(
            "SELECT external_id FROM posts WHERE source_id = ? ORDER BY taken_at DESC",
            (source_id,),
        ).fetchall()

        # Integrity pass first: re-hash local files (within their recheck
        # window) and clear rows whose file is missing/corrupt, so the
        # archive loop below re-downloads exactly those.
        ok, repaired = integrity.verify_source(
            conn, self.data_dir, source_id,
            progress=progress, base=22.0, total_steps=8.0)
        if repaired:
            progress(30, f"Integrity: {repaired} file(s) missing/corrupt \u2014 re-downloading")

        # Re-download anything the integrity pass cleared (older posts aren't
        # covered by the newest-posts loop above).
        repaired_count = self._redownload_cleared(
            source_id, progress, base=32.0, total=10.0)

        new_comments = 0
        for i, row in enumerate(rows):
            pk = row["external_id"]
            progress(42 + 56.0 * (i + 1) / max(len(rows), 1),
                     f"Refreshing comments on post {i + 1}/{len(rows)}")
            new_comments += self._refresh_post_comments(source_id, pk)

        conn.execute(
            "UPDATE sources SET last_refreshed = ? WHERE id = ?",
            (_utcnow(), source_id),
        )
        conn.commit()
        msg = f"Refresh complete \u2014 {new_comments} new comment(s) found"
        if repaired_count:
            msg += f" \u2014 {repaired_count} media file(s) re-downloaded"
        progress(100, msg)
        return {"source_id": source_id, "posts": len(rows),
                "new_comments": new_comments, "repaired_media": repaired_count}

    # ---------------- internals ----------------

    def _save_source(self, source_id: str, user) -> None:
        conn = db.get_conn(self.data_dir)
        pic_path = None
        pic_hash = None
        pic_url = _s(_a(user, "profile_pic_url"))
        if pic_url:
            try:
                pic_path, pic_hash = self._download_url(
                    pic_url,
                    os.path.join(self.media_dir, _safe_dir(source_id)),
                    "profile",
                )
            except Exception:
                pic_path, pic_hash = None, None
        username = _a(user, "username")
        db.upsert_source(conn, {
            "id": source_id,
            "platform": "instagram",
            "external_id": str(_a(user, "pk")),
            "username": username,
            "name": _a(user, "full_name") or username,
            "profile_url": f"https://www.instagram.com/{username}/",
            "profile_pic_url": pic_url,
            "profile_pic_path": pic_path,
            "profile_pic_sha256": pic_hash,
            "meta": json.dumps({
                "followers": _a(user, "follower_count"),
                "following": _a(user, "following_count"),
                "media_count": _a(user, "media_count"),
                "is_private": _a(user, "is_private"),
                "biography": _a(user, "biography"),
            }),
            "created_at": _utcnow(),
            "last_refreshed": _utcnow(),
        })

    def _archive_post(self, source_id: str, m, download: bool) -> bool:
        conn = db.get_conn(self.data_dir)
        post_id = f"ig:{_a(m, 'pk')}"

        # tags: people tagged on the media + @mentions in the caption.
        # All attribute access goes through _a(): fields that don't exist in
        # this instagrapi version (e.g. Media.mentions) are skipped silently
        # instead of crashing the archive run.
        tags = []
        for t in (_a(m, "usertags") or []):
            u = getattr(t, "user", None)
            if u is not None:
                tags.append({"type": "tag", "username": getattr(u, "username", None),
                             "name": getattr(u, "full_name", None) or getattr(u, "username", None),
                             "x": getattr(t, "x", None), "y": getattr(t, "y", None)})
        for t in (_a(m, "mentions") or []):
            u = getattr(t, "user", None)
            if u is not None:
                tags.append({"type": "mention", "username": getattr(u, "username", None),
                             "name": getattr(u, "full_name", None) or getattr(u, "username", None)})

        media_type_raw = _a(m, "media_type")
        product_type = (_a(m, "product_type") or "")
        if media_type_raw == IMAGE:
            media_type = "image"
        elif media_type_raw == VIDEO:
            media_type = "clip" if product_type.lower() == "clips" else "video"
        elif media_type_raw == ALBUM:
            media_type = "album"
        else:
            media_type = str(media_type_raw)

        db.upsert_post(conn, {
            "id": post_id,
            "source_id": source_id,
            "external_id": str(_a(m, "pk")),
            "permalink": f"https://www.instagram.com/p/{_a(m, 'code')}/",
            "media_type": media_type,
            "caption": _a(m, "caption_text") or "",
            "taken_at": _iso(_a(m, "taken_at")),
            "like_count": _a(m, "like_count"),
            "comment_count": _a(m, "comment_count"),
            "share_count": None,  # instagram no longer exposes public share counts
            "view_count": _a(m, "view_count"),
            "reactions": None,
            "tags": json.dumps(tags, ensure_ascii=False),
            "meta": json.dumps({
                "product_type": _a(m, "product_type"),
                "is_video": bool(_a(m, "is_video", False)),
            }, ensure_ascii=False),
            "first_archived_at": _utcnow(),
            "last_refreshed": _utcnow(),
        })

        have_all = conn.execute(
            "SELECT COUNT(*) AS n FROM media_files WHERE post_id = ? AND local_path IS NULL",
            (post_id,),
        ).fetchone()["n"] == 0
        have_any = conn.execute(
            "SELECT COUNT(*) AS n FROM media_files WHERE post_id = ?", (post_id,)
        ).fetchone()["n"] > 0

        if download and (not have_any or not have_all):
            try:
                files = self._download_media(source_id, post_id, m)
                db.replace_media(conn, post_id, files)
            except Exception as e:
                # media can't be downloaded (deleted/private/etc.) — keep the
                # post metadata and its source URLs, just record no local file
                import logging
                logging.getLogger("igarchive").warning(
                    "media download failed for %s: %s", post_id, e)
                db.replace_media(conn, post_id, self._urls_only(post_id, m))

        self._refresh_post_comments(source_id, m.pk)
        return True

    def _cl(self) -> Client:
        """The client for the current run (session or guest)."""
        return getattr(self, "_active", None) or self.client

    def _redownload_cleared(self, source_id: str, progress: ProgressFn,
                            base: float, total: float) -> int:
        """Re-fetch media for posts whose files failed integrity checks (or
        never downloaded). Returns the number of posts repaired."""
        conn = db.get_conn(self.data_dir)
        rows = conn.execute(
            """SELECT DISTINCT mf.post_id FROM media_files mf
               JOIN posts p ON p.id = mf.post_id
               WHERE p.source_id = ? AND mf.local_path IS NULL""",
            (source_id,),
        ).fetchall()
        cl = self._cl()
        fixed = 0
        for i, r in enumerate(rows):
            post_id = r["post_id"]
            progress(base + total * (i + 1) / max(len(rows), 1),
                     f"Re-downloading media {i + 1}/{len(rows)}")
            try:
                pk = int(post_id.split(":", 1)[1])
                m = cl.media_info(pk)
                files = self._download_media(source_id, post_id, m)
                db.replace_media(conn, post_id, files)
                fixed += 1
            except Exception as e:
                import logging
                logging.getLogger("igarchive").warning(
                    "re-download failed for %s: %s", post_id, e)
        return fixed

    def _refresh_post_comments(self, source_id: str, media_pk, max_pages: int = 150) -> int:
        conn = db.get_conn(self.data_dir)
        post_id = f"ig:{media_pk}"
        new_count = 0
        next_min = None
        for _ in range(max_pages):
            try:
                # instagrapi 2.4+: (comments, next_min_id) — pages newest-first
                batch, next_min = self._cl().media_comments_chunk(
                    str(media_pk), 100, next_min
                )
            except Exception:
                break
            for c in batch:
                parent = None
                if getattr(c, "replied_to_comment_id", None):
                    parent = str(c.replied_to_comment_id)
                author = getattr(c, "user", None)
                first = db.upsert_comment(conn, {
                    "id": f"ig:{c.pk}",
                    "post_id": post_id,
                    "external_id": str(c.pk),
                    "parent_external_id": parent,
                    "author_name": (author.full_name or author.username) if author else None,
                    "author_username": author.username if author else None,
                    "author_url": (f"https://www.instagram.com/{author.username}/"
                                   if author and author.username else None),
                    "text": c.text or "",
                    "created_at": _iso(c.created_at_utc),
                    "first_archived_at": _utcnow(),
                    "last_refreshed": _utcnow(),
                })
                if first:
                    new_count += 1
            conn.commit()
            if not next_min:
                break
        return new_count

    # ---------------- downloads ----------------

    def _download_media(self, source_id: str, post_id: str, m) -> list:
        """Download every file of a post into data/media/<source>/<pk>/ and
        return rows for db.replace_media (position, kind, source_url, ...)."""
        dest = os.path.join(self.media_dir, _safe_dir(source_id), str(_a(m, "pk")))
        os.makedirs(dest, exist_ok=True)
        files = []

        cl = self._cl()
        media_type_raw = _a(m, "media_type")
        if media_type_raw == IMAGE:
            paths = [cl.photo_download(_a(m, "pk"), folder=dest)]
            urls = [_s(_a(m, "thumbnail_url"))]
            kinds = ["image"]
        elif media_type_raw == VIDEO:
            pt = (_a(m, "product_type") or "").lower()
            if pt == "igtv":
                paths = [cl.igtv_download(_a(m, "pk"), folder=dest)]
            elif pt == "clips":
                paths = [cl.clip_download(_a(m, "pk"), folder=dest)]
            else:
                paths = [cl.video_download(_a(m, "pk"), folder=dest)]
            urls = [_s(_a(m, "video_url")) or _s(_a(m, "thumbnail_url"))]
            kinds = ["video"]
        elif media_type_raw == ALBUM:
            paths = list(cl.album_download(_a(m, "pk"), folder=dest))
            resources = _a(m, "resources") or []
            urls = [_s(_a(r, "video_url")) or _s(_a(r, "thumbnail_url")) for r in resources]
            kinds = ["video" if _a(r, "video_url") else "image" for r in resources]
            if not urls:
                urls = [_s(_a(m, "thumbnail_url"))] * len(paths)
                kinds = ["image"] * len(paths)
        else:
            paths = [cl.photo_download(_a(m, "pk"), folder=dest)]
            urls = [_s(_a(m, "thumbnail_url"))]
            kinds = ["image"]

        for i, path in enumerate(paths):
            path = str(path)
            ext = os.path.splitext(path)[1] or (".mp4" if kinds[i] == "video" else ".jpg")
            final = os.path.join(dest, f"item{i + 1}{ext}")
            if os.path.abspath(path) != os.path.abspath(final):
                shutil.move(path, final)
            rel = os.path.relpath(final, self.data_dir)
            files.append({
                "position": i,
                "kind": kinds[i] if i < len(kinds) else "image",
                "source_url": urls[i] if i < len(urls) else None,
                "local_path": rel.replace("\\", "/"),
                "sha256": _sha256(final),
                "size_bytes": os.path.getsize(final),
                "archived_at": _utcnow(),
            })
        return files

    def _urls_only(self, post_id: str, m) -> list:
        """Rows with source URLs but no local file (used when a download fails)."""
        files = []
        if _a(m, "media_type") == ALBUM:
            items = [(_s(_a(r, "video_url")) or _s(_a(r, "thumbnail_url")),
                      "video" if _a(r, "video_url") else "image")
                     for r in (_a(m, "resources") or [])]
        else:
            items = [(_s(_a(m, "video_url")) or _s(_a(m, "thumbnail_url")),
                      "video" if _a(m, "media_type") == VIDEO else "image")]
        for i, (url, kind) in enumerate(items):
            files.append({
                "position": i, "kind": kind, "source_url": url,
                "local_path": None, "sha256": None, "size_bytes": None,
                "archived_at": _utcnow(),
            })
        return files

    def _download_url(self, url: str, folder: str, stem: str):
        """Download an arbitrary URL (used for profile pictures). Returns
        (relative_path, sha256) or raises."""
        os.makedirs(folder, exist_ok=True)
        ext = ".jpg"
        for cand in (".jpg", ".png", ".webp", ".jpeg"):
            if cand in (url or "").lower():
                ext = cand
                break
        dest = os.path.join(folder, f"{stem}{ext}")
        url = _s(url)
        try:
            data = self._cl().private.get(url)
        except Exception:
            # fall back to a plain GET without instagram session cookies
            import httpx
            data = httpx.get(url, timeout=30, follow_redirects=True).content
        with open(dest, "wb") as f:
            f.write(data)
        rel = os.path.relpath(dest, self.data_dir).replace("\\", "/")
        return rel, _sha256(dest)