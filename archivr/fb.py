"""Facebook page archiver via the Graph API.

Facebook has no public "read any page" endpoint, so this works with a token
for a page you administer (or a user token that manages pages):

  * A user token with `pages_show_list` returns every managed page through
    /me/accounts, and we remember each page's own token for later use.
  * A page access token works for exactly that one page.

The token is stored in data/sessions/fb_token.json (never the password).
Same archiving contract as the Instagram side: idempotent, hashes media,
and refresh() re-pulls comments on every archived post so late comments
get picked up.
"""

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

import httpx

from . import db
from . import integrity

ProgressFn = Callable[[float, str], None]
ActivityFn = Callable[[str, Optional[str]], None]
IsCancelledFn = Callable[[], bool]
NOOP: ProgressFn = lambda pct, msg: None
NO_CANCEL: IsCancelledFn = lambda: False


def _check_cancel(cancel: Optional[IsCancelledFn]) -> None:
    from .jobs import JobCancelled
    if cancel and cancel():
        raise JobCancelled()

FB_WORKERS = 8

TOKEN_FILENAME = "fb_token.json"
GRAPH = "https://graph.facebook.com"
API_VERSION = "v20.0"

HEADERS = {"User-Agent": "IGArchive/1.0 (local archiving tool)"}


def _safe_dir(name: str) -> str:
    """Make an id safe as a Windows directory name: ':' (in our 'fb:123'
    ids) is reserved on NTFS and makes makedirs fail."""
    return name.replace(":", "_")


class FbError(Exception):
    """User-facing error that can be shown directly in the web UI."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    try:
        # Graph API timestamps look like 2023-01-15T12:34:56+0000
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class FacebookArchiver:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.token_file = os.path.join(data_dir, "sessions", TOKEN_FILENAME)
        self.media_dir = os.path.join(data_dir, "media")
        os.makedirs(os.path.dirname(self.token_file), exist_ok=True)
        os.makedirs(self.media_dir, exist_ok=True)
        self.token: Optional[str] = None
        self.page_tokens: Dict[str, str] = {}
        self._load_token()

    # ---------------- session ----------------

    def _load_token(self) -> None:
        if os.path.exists(self.token_file):
            try:
                with open(self.token_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.token = data.get("token")
                self.page_tokens = data.get("pages", {}) or {}
            except Exception:
                self.token, self.page_tokens = None, {}

    def _save_token(self) -> None:
        os.makedirs(os.path.dirname(self.token_file), exist_ok=True)
        with open(self.token_file, "w", encoding="utf-8") as f:
            json.dump({"token": self.token, "pages": self.page_tokens}, f)

    def is_configured(self) -> bool:
        return bool(self.token)

    def set_token(self, token: str) -> dict:
        token = token.strip()
        if not token:
            raise FbError("Empty token")
        try:
            me = self.api("me", {"fields": "id,name"})
        except FbError as e:
            raise FbError(f"Token rejected by Facebook: {e}") from e
        self.token = token
        self.page_tokens = {}
        pages = []
        try:
            for p in self.my_pages():
                self.page_tokens[p["id"]] = p.get("access_token") or token
                pages.append({"id": p["id"], "name": p["name"]})
        except FbError:
            pass  # token is page-scoped; that's fine
        self._save_token()
        return {"me": me, "pages": pages}

    def session_info(self) -> Optional[dict]:
        if not self.is_configured():
            return None
        try:
            return self.api("me", {"fields": "id,name"})
        except FbError:
            return None

    def my_pages(self) -> list:
        data = self.api("me/accounts", {"fields": "id,name,access_token,category"})
        return data.get("data", [])

    def _token_for(self, page_id: str) -> str:
        return self.page_tokens.get(page_id) or self.token or ""

    # ---------------- Graph API ----------------

    def api(self, path: str, params: Optional[dict] = None, token: Optional[str] = None) -> dict:
        params = dict(params or {})
        if token:
            params["access_token"] = token
        elif self.token:
            params["access_token"] = self.token
        else:
            raise FbError("No Facebook token configured \u2014 add one in Settings.")
        try:
            r = httpx.get(f"{GRAPH}/{API_VERSION}/{path}", params=params,
                          headers=HEADERS, timeout=30, follow_redirects=True)
        except httpx.HTTPError as e:
            raise FbError(f"Facebook request failed: {e}") from e
        if r.status_code != 200:
            try:
                msg = r.json().get("error", {}).get("message", r.text[:300])
            except Exception:
                msg = r.text[:300]
            raise FbError(f"Facebook API error ({r.status_code}): {msg}")
        return r.json()

    # ---------------- archiving ----------------

    def archive_page(self, page_id: str, amount: int, progress: ProgressFn = NOOP,
                     activity: Optional[ActivityFn] = None,
                     cancel: IsCancelledFn = NO_CANCEL) -> dict:
        token = self._token_for(page_id)
        if not token:
            raise FbError("No token available for this page \u2014 add a token in Settings.")

        progress(2, "Loading page info\u2026")
        try:
            info = self.api(page_id, {"fields": "id,name,link,picture{url},fan_count,about"}, token)
        except FbError as e:
            raise FbError(f"Could not load page {page_id}: {e}") from e
        source_id = f"fb:{page_id}"
        self._save_source(source_id, info, token)

        posts = self._get_posts(page_id, amount, token, progress)
        if not posts:
            progress(100, "No posts found for this page")
            return {"source_id": source_id, "posts": 0, "new_comments": 0}

        # parallel archive with per-post activity tiles
        stats = {"archived": 0, "failed": 0}
        lock = threading.Lock()
        done = 0

        def work(p):
            _check_cancel(cancel)
            pid = p.get("id", "?")
            if activity:
                activity(pid, f"post {pid.split('_')[-1]}: media + comments")
            try:
                self._archive_post(source_id, p, token, download=True)
                return True
            except Exception as e:
                log.warning("fb post %s failed: %s", pid, e)
                if activity:
                    activity(pid, f"post {pid}: FAILED — {str(e)[:60]}")
                return False

        with ThreadPoolExecutor(max_workers=FB_WORKERS) as pool:
            futures = [pool.submit(work, p) for p in posts]
            for fut in as_completed(futures):
                ok = fut.result()
                with lock:
                    done += 1
                    stats["archived" if ok else "failed"] += 1
                    progress(5 + 80.0 * done / len(posts),
                             f"Archiving {done}/{len(posts)} posts"
                             + (f" — {stats['failed']} failed" if stats["failed"] else ""))
            if activity:
                activity("_all", None)

        conn = db.get_conn(self.data_dir, source_id)
        conn.execute("UPDATE sources SET last_refreshed = ? WHERE id = ?",
                     (_utcnow(), source_id))
        conn.commit()
        progress(100, f"Archived {stats['archived']}/{len(posts)} posts"
                 + (f" ({stats['failed']} skipped)" if stats["failed"] else ""))
        return {"source_id": source_id, "posts": stats["archived"]}

    def refresh_page(self, source_id: str, progress: ProgressFn = NOOP,
                     activity: Optional[ActivityFn] = None,
                     cancel: IsCancelledFn = NO_CANCEL,
                     only=None, exclude=None) -> dict:
        conn = db.get_conn(self.data_dir, source_id)
        source = db.get_source(conn, source_id)
        if source is None or source["platform"] != "facebook":
            raise FbError("Source not found")
        page_id = source["external_id"]
        token = self._token_for(page_id)
        if not token:
            raise FbError("No token available for this page \u2014 add a token in Settings.")

        posts = self._get_posts(page_id, 25, token, progress)
        # Optional selection: only=[] is "all"; exclude drops specific ones.
        if only:
            wanted = {str(x).split(":", 1)[-1] for x in only}
            posts = [p for p in posts if p.get("id", "").split(":", 1)[-1] in wanted]
        if exclude:
            skip = {str(x).split(":", 1)[-1] for x in exclude}
            posts = [p for p in posts if p.get("id", "").split(":", 1)[-1] not in skip]
        done = 0
        lock = threading.Lock()

        def work(p):
            _check_cancel(cancel)
            pid = p.get("id", "?")
            if activity:
                activity(pid, f"post {pid.split('_')[-1]}: refresh")
            try:
                self._archive_post(source_id, p, token, download=True)
            finally:
                if activity:
                    activity(pid, None)

        with ThreadPoolExecutor(max_workers=FB_WORKERS) as pool:
            for _ in pool.map(work, posts):
                with lock:
                    done += 1
                    progress(2 + 18.0 * done / max(len(posts), 1),
                             f"Refreshing {done}/{len(posts)} recent posts")

        rows = conn.execute(
            "SELECT external_id FROM posts WHERE source_id = ? ORDER BY taken_at DESC",
            (source_id,),
        ).fetchall()

        # Integrity pass: re-hash local files and queue missing/corrupt ones
        # for re-download (handled by the archive loop above/below).
        ok, repaired = integrity.verify_source(
            conn, self.data_dir, source_id,
            progress=progress, base=20.0, total_steps=6.0)
        if repaired:
            progress(26, f"Integrity: {repaired} file(s) missing/corrupt \u2014 re-downloading")

        # Re-download anything the integrity pass cleared.
        repaired_count = self._redownload_cleared(
            source_id, token, progress, base=28.0, total=8.0)

        new_comments = 0
        cdone = 0

        def cwork(ext_id):
            _check_cancel(cancel)
            if activity:
                activity(f"c{ext_id}", f"post {ext_id.split('_')[-1]}: comments")
            try:
                return self._refresh_post_comments(source_id, ext_id, token)
            finally:
                if activity:
                    activity(f"c{ext_id}", None)

        with ThreadPoolExecutor(max_workers=FB_WORKERS) as pool:
            for n in pool.map(cwork, [r["external_id"] for r in rows]):
                new_comments += n
                cdone += 1
                progress(36 + 62.0 * cdone / max(len(rows), 1),
                         f"Refreshing comments {cdone}/{len(rows)} posts")

        conn.execute("UPDATE sources SET last_refreshed = ? WHERE id = ?",
                     (_utcnow(), source_id))
        conn.commit()
        msg = f"Refresh complete \u2014 {new_comments} new comment(s) found"
        if repaired_count:
            msg += f" \u2014 {repaired_count} media file(s) re-downloaded"
        progress(100, msg)
        return {"source_id": source_id, "posts": len(rows),
                "new_comments": new_comments, "repaired_media": repaired_count}

    def refresh_post(self, source_id: str, post_id: str,
                     progress: ProgressFn = NOOP,
                     activity: Optional[ActivityFn] = None,
                     cancel: IsCancelledFn = NO_CANCEL) -> dict:
        """Refresh one Facebook post (counts, media, comments)."""
        conn = db.get_conn(self.data_dir, source_id)
        source = db.get_source(conn, source_id)
        if source is None or source["platform"] != "facebook":
            raise FbError("Source not found")
        page_id = source["external_id"]
        token = self._token_for(page_id)
        if not token:
            raise FbError("No token available for this page \u2014 add a token in Settings.")
        fb_id = post_id.split(":", 1)[-1]
        fields = ("id,created_time,message,permalink_url,full_picture,shares,"
                  "reactions.summary(true),comments.summary(true),"
                  "attachments{media_type,title,url,description,"
                  "media{image{src},source,is_playable},"
                  "subattachments{media_type,media{image{src},source},url,title}},"
                  "message_tags{id,name,type}")
        try:
            p = self.api(fb_id, {"fields": fields}, token)
        except FbError as e:
            raise FbError(f"Could not fetch post {post_id}: {e}") from e
        progress(30, f"Archiving post {fb_id}\u2026")
        self._archive_post(source_id, p, token, download=True)
        conn.execute("UPDATE sources SET last_refreshed = ? WHERE id = ?",
                     (_utcnow(), source_id))
        conn.commit()
        progress(100, f"Post {fb_id} refreshed")
        return {"source_id": source_id, "posts": 1}

    # ---------------- internals ----------------

    def _get_posts(self, page_id: str, amount: int, token: str,
                   progress: ProgressFn) -> List[dict]:
        fields = (
            "id,created_time,message,permalink_url,full_picture,shares,"
            "reactions.summary(true),comments.summary(true),"
            "attachments{media_type,title,url,description,"
            "media{image{src},source,is_playable},"
            "subattachments{media_type,media{image{src},source},url,title}},"
            "message_tags{id,name,type}"
        )
        out: List[dict] = []
        url = f"{GRAPH}/{API_VERSION}/{page_id}/posts"
        params = {"fields": fields, "limit": 100, "access_token": token}
        pages = 0
        while url and pages < 200 and (amount <= 0 or len(out) < amount):
            try:
                r = httpx.get(url, params=params if pages == 0 else None,
                              headers=HEADERS, timeout=30, follow_redirects=True)
            except httpx.HTTPError as e:
                raise FbError(f"Could not fetch posts: {e}") from e
            if r.status_code != 200:
                try:
                    msg = r.json().get("error", {}).get("message", r.text[:300])
                except Exception:
                    msg = r.text[:300]
                raise FbError(f"Facebook API error ({r.status_code}): {msg}")
            data = r.json()
            out.extend(data.get("data", []))
            url = data.get("paging", {}).get("next")
            params = None  # paging URLs already carry every param incl. the token
            pages += 1
            progress(4, f"Fetched {len(out)} posts\u2026")
        return out[:amount] if amount > 0 else out

    def _save_source(self, source_id: str, info: dict, token: str) -> None:
        conn = db.get_conn(self.data_dir, source_id)
        pic_url = (info.get("picture") or {}).get("data", {}).get("url")
        pic_path = pic_hash = None
        if pic_url:
            try:
                pic_path, pic_hash = self._download_url(pic_url, token,
                                                        os.path.join(self.media_dir, _safe_dir(source_id)), "profile")
            except Exception:
                pass
        db.upsert_source(conn, {
            "id": source_id,
            "platform": "facebook",
            "external_id": info.get("id"),
            "username": info.get("id"),
            "name": info.get("name") or info.get("id"),
            "profile_url": info.get("link"),
            "profile_pic_url": pic_url,
            "profile_pic_path": pic_path,
            "profile_pic_sha256": pic_hash,
            "meta": json.dumps({
                "fan_count": info.get("fan_count"),
                "about": info.get("about"),
            }),
            "created_at": _utcnow(),
            "last_refreshed": _utcnow(),
        })

    def _archive_post(self, source_id: str, p: dict, token: str, download: bool) -> None:
        conn = db.get_conn(self.data_dir, source_id)
        post_id = f"fb:{p['id']}"

        like_count = None
        reactions = None
        if p.get("reactions", {}).get("summary"):
            like_count = p["reactions"]["summary"].get("total_count")
            reactions = {"total": like_count}
        share_count = None
        if p.get("shares") and isinstance(p["shares"], dict):
            share_count = p["shares"].get("count")
        comment_count = None
        if p.get("comments", {}).get("summary"):
            comment_count = p["comments"]["summary"].get("total_count")

        tags = []
        for t in (p.get("message_tags") or {}).get("data", []):
            tags.append({"type": t.get("type", "tag"), "id": t.get("id"),
                         "name": t.get("name")})

        media_type = self._post_media_type(p)

        db.upsert_post(conn, {
            "id": post_id,
            "source_id": source_id,
            "external_id": p["id"],
            "permalink": p.get("permalink_url") or f"https://www.facebook.com/{p['id']}",
            "media_type": media_type,
            "caption": p.get("message") or "",
            "taken_at": _iso(p.get("created_time")),
            "like_count": like_count,
            "comment_count": comment_count,
            "share_count": share_count,
            "view_count": None,
            "reactions": json.dumps(reactions) if reactions else None,
            "tags": json.dumps(tags, ensure_ascii=False),
            "meta": json.dumps({"is_published": p.get("is_published", True)},
                               ensure_ascii=False),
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
                files = self._collect_media(source_id, post_id, p, token)
                db.replace_media(conn, post_id, files)
            except Exception as e:
                import logging
                logging.getLogger("igarchive").warning(
                    "media download failed for %s: %s", post_id, e)
                files = self._urls_only(post_id, p)
                db.replace_media(conn, post_id, files)

        self._refresh_post_comments(source_id, p["id"], token)

    def _post_media_type(self, p: dict) -> str:
        atts = (p.get("attachments") or {}).get("data") or []
        if not atts:
            return "text"
        t = (atts[0].get("media_type") or "text").lower()
        mapping = {"photo": "image", "video": "video", "album": "album",
                   "animated_image_autoplay": "video", "cover_photo": "image"}
        return mapping.get(t, t)

    def _collect_media(self, source_id: str, post_id: str, p: dict, token: str) -> list:
        """Resolve attachment media URLs (images/videos) and download them."""
        urls: List[tuple] = []  # (kind, url)
        atts = (p.get("attachments") or {}).get("data") or []
        for att in atts:
            sub = (att.get("subattachments") or {}).get("data") or []
            if sub:
                for s in sub:
                    u = self._attachment_url(s)
                    if u:
                        urls.append(u)
            else:
                u = self._attachment_url(att)
                if u:
                    urls.append(u)
        if not urls and p.get("full_picture"):
            urls.append(("image", p["full_picture"]))

        files = []
        for i, (kind, url) in enumerate(urls):
            local = None
            sha = size = None
            try:
                local, sha, size = self._download_url(url, token,
                    os.path.join(self.media_dir, _safe_dir(source_id), _safe_dir(post_id)), f"item{i + 1}",
                    kind)
            except Exception:
                local, sha, size = None, None, None
            files.append({
                "position": i, "kind": kind, "source_url": url,
                "local_path": local, "sha256": sha, "size_bytes": size,
                "archived_at": _utcnow(),
            })
        return files

    def _attachment_url(self, att: dict) -> Optional[tuple]:
        media = att.get("media") or {}
        img = (media.get("image") or {}).get("src")
        if img:
            return ("image", img)
        src = media.get("source")
        if src:
            return ("video", src)
        return None

    def _urls_only(self, post_id: str, p: dict) -> list:
        urls = []
        atts = (p.get("attachments") or {}).get("data") or []
        for att in atts:
            sub = (att.get("subattachments") or {}).get("data") or []
            items = sub or [att]
            for it in items:
                u = self._attachment_url(it)
                if u:
                    urls.append(u)
        if not urls and p.get("full_picture"):
            urls.append(("image", p["full_picture"]))
        return [{
            "position": i, "kind": k, "source_url": u,
            "local_path": None, "sha256": None, "size_bytes": None,
            "archived_at": _utcnow(),
        } for i, (k, u) in enumerate(urls)]

    def _redownload_cleared(self, source_id: str, token: str, progress: ProgressFn,
                            base: float, total: float) -> int:
        """Re-fetch media for posts whose files failed integrity checks."""
        conn = db.get_conn(self.data_dir, source_id)
        rows = conn.execute(
            """SELECT DISTINCT mf.post_id, p.external_id FROM media_files mf
               JOIN posts p ON p.id = mf.post_id
               WHERE p.source_id = ? AND mf.local_path IS NULL""",
            (source_id,),
        ).fetchall()
        fixed = 0
        for i, r in enumerate(rows):
            post_id = r["post_id"]
            ext_id = r["external_id"]
            progress(base + total * (i + 1) / max(len(rows), 1),
                     f"Re-downloading media {i + 1}/{len(rows)}")
            try:
                p = self.api(ext_id, {
                    "fields": "id,message,permalink_url,full_picture,"
                              "attachments{media_type,media{image{src},source},"
                              "subattachments{media_type,media{image{src},source}}}"},
                    token)
                files = self._collect_media(source_id, post_id, p, token)
                db.replace_media(conn, post_id, files)
                fixed += 1
            except Exception as e:
                import logging
                logging.getLogger("igarchive").warning(
                    "re-download failed for %s: %s", post_id, e)
        return fixed

    def _refresh_post_comments(self, source_id: str, post_external_id: str,
                               token: str, max_pages: int = 100) -> int:
        conn = db.get_conn(self.data_dir, source_id)
        post_id = f"fb:{post_external_id}"
        new_count = 0

        def ingest(comment: dict, parent: Optional[str]) -> None:
            nonlocal new_count
            frm = comment.get("from") or {}
            now = _utcnow()
            db.upsert_comment_author(
                conn, "facebook", frm.get("id"), frm.get("id"), frm.get("name"),
                (f"https://www.facebook.com/{frm.get('id')}"
                 if frm.get("id") else None),
                now)
            attachment = comment.get("attachment") or {}
            mkind = murl = None
            if attachment.get("media"):
                img = (attachment["media"].get("image") or {}).get("src")
                if img:
                    mkind = "sticker" if attachment.get("type") == "STICKER" else "image"
                    murl = _s(img)
            elif attachment.get("unshimmed_url"):
                mkind, murl = "image", _s(attachment["unshimmed_url"])
            is_new = db.upsert_comment(conn, {
                "id": f"fb:{comment['id']}",
                "post_id": post_id,
                "external_id": comment["id"],
                "parent_external_id": parent,
                "author_id": (f"fb:{frm.get('id')}" if frm.get("id") else None),
                "author_name": frm.get("name"),
                "author_username": frm.get("id"),
                "author_url": (f"https://www.facebook.com/{frm.get('id')}"
                               if frm.get("id") else None),
                "text": comment.get("message") or "",
                "media_kind": mkind,
                "media_url": murl,
                "media_path": None,
                "media_sha256": None,
                "created_at": _iso(comment.get("created_time")),
                "first_archived_at": now,
                "last_refreshed": now,
            })
            if is_new:
                new_count += 1

        # top-level comments
        url = f"{GRAPH}/{API_VERSION}/{post_external_id}/comments"
        params = {"fields": "id,message,created_time,from{id,name},comment_count,attachment{type,media,image,unshimmed_url}",
                  "limit": 100, "access_token": token}
        pages = 0
        while url and pages < max_pages:
            try:
                r = httpx.get(url, params=params if pages == 0 else None,
                              headers=HEADERS, timeout=30, follow_redirects=True)
            except httpx.HTTPError:
                break
            if r.status_code != 200:
                break
            data = r.json()
            for c in data.get("data", []):
                ingest(c, None)
                # one level of replies
                if int(c.get("comment_count") or 0) > 0:
                    self._ingest_replies(c["id"], token, ingest)
            conn.commit()
            url = data.get("paging", {}).get("next")
            params = None
            pages += 1
        return new_count

    def _ingest_replies(self, comment_id: str, token: str, ingest) -> None:
        url = f"{GRAPH}/{API_VERSION}/{comment_id}/comments"
        params = {"fields": "id,message,created_time,from{id,name},attachment{type,media,image,unshimmed_url}",
                  "limit": 100, "access_token": token}
        pages = 0
        while url and pages < 20:
            try:
                r = httpx.get(url, params=params if pages == 0 else None,
                              headers=HEADERS, timeout=30, follow_redirects=True)
            except httpx.HTTPError:
                break
            if r.status_code != 200:
                break
            data = r.json()
            for c in data.get("data", []):
                ingest(c, comment_id)
            url = data.get("paging", {}).get("next")
            params = None
            pages += 1

    # ---------------- downloads ----------------

    def _download_url(self, url: str, token: str, folder: str, stem: str, kind: str = "image"):
        """Download a Graph/CDN URL (fbcdn URLs accept the token as a query
        param). Returns (relative_path, sha256, size)."""
        os.makedirs(folder, exist_ok=True)
        ext = ".mp4" if kind == "video" else ".jpg"
        if kind != "video" and url:
            low = url.lower()
            for cand in (".png", ".webp", ".jpeg", ".gif", ".jpg"):
                if cand in low:
                    ext = cand
                    break
        dest = os.path.join(folder, f"{stem}{ext}")

        sep = "&" if "?" in url else "?"
        fetch_url = url + sep + "access_token=" + token
        with httpx.stream("GET", fetch_url, headers=HEADERS, timeout=60,
                          follow_redirects=True) as r:
            r.raise_for_status()
            size = 0
            h = hashlib.sha256()
            with open(dest, "wb") as f:
                for chunk in r.iter_bytes(1024 * 1024):
                    f.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
        rel = os.path.relpath(dest, self.data_dir).replace("\\", "/")
        return rel, h.hexdigest(), size