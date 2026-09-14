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
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx

try:  # Chrome-TLS impersonation for the guest (unauthenticated) web paths
    from curl_cffi import requests as _creq
except ImportError:  # graceful degradation: guest mode will be limited
    _creq = None

from datetime import datetime, timezone
from typing import Callable, List, Optional

from instagrapi import Client
from instagrapi.exceptions import LoginRequired

from . import db
from . import integrity
from .jobs import JobCancelled

log = logging.getLogger("igarchive")

# Concurrency: instagrapi clients are NOT thread-safe (shared request state),
# so each worker thread gets its own client bound to the same saved session.
# 10-15 posts in flight is aggressive but tolerated for read-only endpoints.
MAX_WORKERS = 12

# instagrapi's default HTTP timeout is 1 second with silent internal
# retries; give requests a real timeout so failures surface and unwind.
REQUEST_TIMEOUT = 15

# Guest requests carry no account, but the shared IP can still be rate-gated.
# We got login-walled (is_from_rle) on 2026-09-12 after ~2.3k post fetches at
# full tilt; the wall lifted after ~2h of quiet. Post-page pacing stays above
# ~0.2s; comments have never been gated at any speed we've run, so they get
# their own (near-free) pacer.
GUEST_PAGE_DELAY_FAST = 0.2      # seconds between POST-PAGE requests when healthy
GUEST_COMMENT_DELAY_FAST = 0.02  # seconds between COMMENT requests when healthy
GUEST_PAGE_DELAY_SLOW = 4.0      # seconds between requests after throttling

# Posts per page for the post-list walk. The browser sends 12; the endpoint
# honors much larger pages. Tested ceiling: 750 OK, 1000+ hard-fails (HTTP
# 500). 750 = the whole 2262-post list in ~3 requests. DO NOT go lower —
# small pages mean many rapid requests, which is exactly what trips the
# list route's rate limit (error 1675004).
GUEST_LIST_PAGE_SIZE = 750

# Guest archive workers. Each post = 1 page fetch + comment pagination, all
# paced by the shared pacers, which self-throttle under the anonymous gate.
GUEST_WORKERS = 12

# Runtime-tunable view of the constants above (adjusted via Settings →
# Performance). keys map 1:1 to the module globals.
_TUNING_KEYS = {
    "list_page_size": "GUEST_LIST_PAGE_SIZE",
    "post_delay": "GUEST_PAGE_DELAY_FAST",
    "comment_delay": "GUEST_COMMENT_DELAY_FAST",
    "backoff_delay": "GUEST_PAGE_DELAY_SLOW",
    "workers": "GUEST_WORKERS",
}

TUNING_INFO = {
    "list_page_size": {
        "label": "Posts per list page",
        "kind": "int", "min": 12, "max": 900,
        "recommended": 750,
        "desc": ("How many posts the post-list walk requests per GraphQL page. "
                 "The full profile list costs ceil(posts / this) requests. "
                 "IMPORTANT: do NOT move this lower — small pages mean many "
                 "rapid requests, which trips Instagram's list rate limit "
                 "(the archive then stops mid-walk). Higher than ~900 makes "
                 "the request hard-fail (HTTP 500); the walk self-heals by "
                 "halving, but you lose time. Recommended: 750."),
    },
    "post_delay": {
        "label": "Post request delay (s)",
        "kind": "float", "min": 0.0, "max": 10.0, "step": 0.05,
        "recommended": 0.2,
        "desc": ("Minimum gap between POST-PAGE requests (profile pages, post "
                 "pages). This is the dial that influences Instagram's "
                 "anonymous login-wall — the gate that blocks post fetching "
                 "for hours. DO NOT move this much lower to avoid walls; if "
                 "you get walled, only quiet time (or a new IP) lifts it. "
                 "Recommended: 0.2s."),
    },
    "comment_delay": {
        "label": "Comment request delay (s)",
        "kind": "float", "min": 0.0, "max": 10.0, "step": 0.01,
        "recommended": 0.02,
        "desc": ("Minimum gap between COMMENT-page requests. Comments have "
                 "never been rate-gated at any speed tested, so this can sit "
                 "near zero for blazing comment walks. Instagram caps ~12–14 "
                 "comments per page regardless of what we ask, so comment "
                 "walks are many small requests — this dial mostly controls "
                 "how fast mega-comment posts finish. Recommended: 0.02s."),
    },
    "backoff_delay": {
        "label": "Backoff delay (s)",
        "kind": "float", "min": 1.0, "max": 60.0, "step": 1.0,
        "recommended": 4.0,
        "desc": ("Ceiling the pacers back off to after any pushback (rate "
                 "limit / error). Higher = more cautious recovery when "
                 "Instagram pushes back mid-run. Recommended: 4s."),
    },
    "workers": {
        "label": "Workers",
        "kind": "int", "min": 1, "max": 32,
        "recommended": 12,
        "desc": ("Parallel archive workers. More workers = more posts archived "
                 "simultaneously, but also higher aggregate request rate "
                 "(workers ÷ delay), which is what can attract gates. 6 is "
                 "polite; 12 is the tested sweet spot; beyond ~16 returns "
                 "diminish. Applies to the NEXT archive job, not one already "
                 "running. Recommended: 12."),
    },
}


def get_tuning() -> dict:
    """Current runtime tuning values (the live module globals)."""
    return {k: globals()[g] for k, g in _TUNING_KEYS.items()}


def _live_workers() -> int:
    """Worker count for guest pools — reads the live GUEST_WORKERS global so
    the Performance panel's setting applies to every archive/refresh path.
    (MAX_WORKERS stays the cap for logged-in runs, which are not IP-gated.)"""
    try:
        w = int(globals().get("GUEST_WORKERS", 12))
    except (TypeError, ValueError):
        w = 12
    return max(1, min(w, MAX_WORKERS))


def set_tuning(**vals) -> dict:
    """Apply validated tuning values to the live module globals + pacers.
    Returns the resulting full tuning dict. Raises ValueError on bad input."""
    clamped = {}
    for key, val in vals.items():
        if key not in _TUNING_KEYS or val is None:
            continue
        info = TUNING_INFO[key]
        try:
            v = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"{info['label']}: not a number")
        v = max(info["min"], min(info["max"], v))
        if info["kind"] == "int":
            v = int(round(v))
        clamped[key] = v
    if "list_page_size" in clamped:
        globals()["GUEST_LIST_PAGE_SIZE"] = clamped["list_page_size"]
    if "post_delay" in clamped:
        globals()["GUEST_PAGE_DELAY_FAST"] = clamped["post_delay"]
        _GUEST_PACER.set_fast(clamped["post_delay"])
    if "comment_delay" in clamped:
        globals()["GUEST_COMMENT_DELAY_FAST"] = clamped["comment_delay"]
        _GUEST_COMMENT_PACER.set_fast(clamped["comment_delay"])
    if "backoff_delay" in clamped:
        globals()["GUEST_PAGE_DELAY_SLOW"] = clamped["backoff_delay"]
        _GUEST_PACER.set_slow(clamped["backoff_delay"])
        _GUEST_COMMENT_PACER.set_slow(clamped["backoff_delay"])
    if "workers" in clamped:
        globals()["GUEST_WORKERS"] = clamped["workers"]
    return get_tuning()

_tls = threading.local()


class AdaptivePacer:
    """Process-wide pacing for guest (IP-bound) requests. All worker threads
    share one pacer: it sleeps `delay` seconds between Instagram calls, where
    `delay` decays toward FAST while responses are clean and climbs toward
    SLOW when Instagram pushes back (429 / rate-gate / error shells).
    Two instances exist: one for POST requests (profile/post pages — the
    traffic that can attract the login wall) and one for COMMENT requests
    (never observed gated), so comments can run near-free."""

    def __init__(self, fast: float, slow: float):
        self._lock = threading.Lock()
        self._fast = fast
        self._slow = slow
        self._delay = fast
        self._last = 0.0

    def set_fast(self, v: float) -> None:
        with self._lock:
            self._fast = max(0.0, float(v))
            self._delay = min(self._delay, self._fast) if self._delay <= self._slow else self._fast

    def set_slow(self, v: float) -> None:
        with self._lock:
            self._slow = max(0.1, float(v))

    def wait(self):
        """Sleep enough to respect the current delay since the last call."""
        with self._lock:
            now = time.monotonic()
            delta = now - self._last
            sleep = self._delay - delta
            self._last = now + max(0.0, sleep)
        if sleep > 0:
            time.sleep(sleep)

    def success(self):
        """Clean response: decay delay toward FAST by 10%."""
        with self._lock:
            self._delay = self._fast + (
                self._delay - self._fast) * 0.9

    def throttle(self):
        """Pushback: jump delay toward SLOW by 25% per strike."""
        with self._lock:
            self._delay = self._slow - (
                self._slow - self._delay) * 0.75


_GUEST_PACER = AdaptivePacer(GUEST_PAGE_DELAY_FAST, GUEST_PAGE_DELAY_SLOW)
_GUEST_COMMENT_PACER = AdaptivePacer(GUEST_COMMENT_DELAY_FAST, GUEST_PAGE_DELAY_SLOW)

ProgressFn = Callable[[float, str], None]
IsCancelledFn = Callable[[], bool]
NOOP: ProgressFn = lambda pct, msg: None
NO_CANCEL: IsCancelledFn = lambda: False


def _check_cancel(cancel: Optional[IsCancelledFn]) -> None:
    """Raise JobCancelled at a safe checkpoint (between HTTP requests) when
    the user cancelled the job or the watchdog flagged a stalled worker."""
    if cancel and cancel():
        raise JobCancelled()

SESSION_FILENAME = "ig_session.json"

IMAGE, VIDEO, ALBUM = 1, 2, 8

# The private comments endpoint yields ~15 comments per page, so a post with
# 5.8k comments needs ~400 pages. Cap high enough to cover those; the loop
# also breaks whenever the server stops serving (has_more=false, empty page,
# or a repeated cursor), so the cap is only a safety net.
MAX_COMMENT_PAGES = 600


class WebGuest:
    """Unauthenticated Instagram access via the public web, impersonating a
    Chrome TLS fingerprint (curl_cffi). The private app API rejects all
    anonymous clients (login_required), but these paths work exactly like an
    incognito browser session:
      - profile page HTML  -> user id, counts, profile pic, first ~12 shortcodes
      - post page HTML     -> full media object (urls, counts, caption, tags)
                              + first page of comments (incl. GIF payloads)
      - web_profile_info   -> post list beyond the first 12 (rate-gated;
                              retried with backoff; may fail on busy IPs)
    Like any incognito visit, media BYTES come from Instagram's public CDN
    with no cookies and no association with any account."""

    UA_APP_ID = "936619743392459"

    def __init__(self):
        if _creq is None:
            raise IgError("curl_cffi is not installed — guest mode unavailable")
        self._s = _creq.Session(impersonate="chrome")
        self._warmed = False

    def _warm(self):
        """Visit the homepage once to collect cookies like a real browser."""
        if self._warmed:
            return
        self._s.get("https://www.instagram.com/",
                    headers={"Sec-Fetch-Dest": "document",
                             "Sec-Fetch-Mode": "navigate",
                             "Sec-Fetch-Site": "none"}, timeout=30)
        self._warmed = True

    # ---------------- raw fetch + parse ----------------

    def _get_html(self, url: str, referer: Optional[str] = None) -> str:
        self._warm()
        headers = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                   "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
                   "Sec-Fetch-Site": "same-origin" if referer else "none",
                   "Upgrade-Insecure-Requests": "1"}
        if referer:
            headers["Referer"] = referer
        _GUEST_PACER.wait()
        r = self._s.get(url, headers=headers, timeout=30)
        if r.status_code != 200:
            _GUEST_PACER.throttle()
            raise IgError(f"Instagram returned HTTP {r.status_code} for {url}")
        _GUEST_PACER.success()
        return r.text

    @staticmethod
    def _sjs_blobs(html: str) -> list:
        """All data-sjs JSON payload blobs from the page."""
        blobs = []
        for m in re.finditer(r'<script type="application/json"[^>]*data-sjs[^>]*>', html):
            start = m.end()
            end = html.find("</script>", start)
            if end > start:
                blobs.append(html[start:end])
        return blobs

    @staticmethod
    def _find_dicts(obj, marker: str, out: list, depth: int = 0):
        if depth > 20:
            return
        if isinstance(obj, dict):
            if marker in obj:
                out.append(obj)
            for v in obj.values():
                WebGuest._find_dicts(v, marker, out, depth + 1)
        elif isinstance(obj, list):
            for v in obj:
                WebGuest._find_dicts(v, marker, out, depth + 1)

    # ---------------- profile ----------------

    def profile(self, username: str) -> dict:
        """Public profile data from the profile page HTML (no rate gate).
        Also extracts the post-list pagination cursor embedded in the page."""
        html = self._get_html(f"https://www.instagram.com/{username}/")
        m = re.search(r'<meta[^>]+property="og:description"[^>]+content="([^"]*)"', html)
        followers = following = posts = None
        if m:
            mm = re.search(r'([\d,.]+)\s*Followers?,\s*([\d,.]+)\s*Following,\s*([\d,.]+)\s*Posts', m.group(1))
            if mm:
                def num(x):
                    x = x.replace(",", "")
                    if x.endswith("m"):
                        return int(float(x[:-1]) * 1_000_000)
                    if x.endswith("k"):
                        return int(float(x[:-1]) * 1_000)
                    return int(x)
                followers, following, posts = num(mm.group(1)), num(mm.group(2)), num(mm.group(3))
        uid = None
        pm = re.search(r'"profilePage_([0-9]+)"', html)
        if pm:
            uid = pm.group(1)
        if not uid:
            raise IgError(f"Could not load profile @{username} (guest mode) — "
                          "Instagram did not serve the page (private or blocked?)")
        pic = None
        pm2 = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html)
        if pm2:
            pic = pm2.group(1).replace("&amp;", "&")
        # first batch of post shortcodes embedded in the page (grid links are
        # relative paths like /p/CODE/ and /reel/CODE/) + pagination cursor
        codes = []
        seen = set()
        for cm in re.finditer(r'/(?:p|reel)/([A-Za-z0-9_-]{5,20})', html):
            c = cm.group(1)
            if c not in seen:
                seen.add(c)
                codes.append(c)
        posts_cursor = None
        for b in self._sjs_blobs(html):
            if "polaris_ordered_timeline_connection" not in b:
                continue
            try:
                d = json.loads(b)
            except Exception:
                continue
            conns = []
            self._find_dicts(d, "polaris_ordered_timeline_connection", conns)
            for c in conns:
                cursor = (c.get("page_info") or {}).get("end_cursor")
                if cursor:
                    posts_cursor = cursor
                    break
            if posts_cursor:
                break
        # page context for later /api/graphql pagination (lsd + rev)
        self._last_profile_html = html
        # page-level context values the /api/graphql form requires
        rev = re.search(r'"client_revision":(\d+)', html)
        return {"id": uid, "username": username, "followers": followers,
                "following": following, "media_count": posts,
                "profile_pic_url": pic, "shortcodes": codes,
                "posts_cursor": posts_cursor,
                "rev": rev.group(1) if rev else None}

    def post(self, shortcode: str) -> Optional[dict]:
        """Full media dict for a post from its public page: pk, code, caption,
        taken_at, like/comment counts, media URLs, tagged users, and the
        first page of comments (comments_connection, incl. giphy payloads).
        Returns None for private/deleted/restricted posts."""
        html = self._get_html(f"https://www.instagram.com/p/{shortcode}/")
        # keep the page context for later /api/graphql pagination calls (lsd)
        self._last_post_html = html
        i = html.find("image_versions2")
        if i == -1:
            return None
        start = html.rfind("<script", 0, i)
        blob = json.loads(html[html.find(">", start) + 1:html.find("</script>", i)])
        holders = []
        self._find_dicts(blob, "image_versions2", holders)
        if not holders:
            return None
        m = holders[0]
        # The top-level post node carries pk/code plus the embedded comment
        # page (comments_connection) as a SIBLING of the media fields — find
        # it by walking up from any dict that has both pk and the connection.
        parent = m
        tops = []

        def _find_post_node(o, depth=0):
            if depth > 20 or tops:
                return
            if isinstance(o, dict):
                if "pk" in o and "comments_connection" in o:
                    tops.append(o)
                    return
                for v in o.values():
                    _find_post_node(v, depth + 1)
            elif isinstance(o, list):
                for v in o:
                    _find_post_node(v, depth + 1)

        _find_post_node(blob)
        node = tops[0] if tops else m
        # tagged users: usually node.usertags.in (list of {user, x, y});
        # tolerate the alternate shape usertags -> in/user
        tags_in = ((m.get("usertags") or {}).get("in")
                   or (node.get("usertags") or {}).get("in") or [])
        usertags = []
        for t in tags_in:
            if isinstance(t, dict) and isinstance(t.get("user"), dict):
                usertags.append({"user": t.get("user"),
                                 "x": t.get("x"), "y": t.get("y")})
        # normalize: album children live in carousel_media
        kids = m.get("carousel_media") or []
        out = {
            "pk": str(m.get("pk") or m.get("id", "").split("_")[0]),
            "code": m.get("code") or shortcode,
            "media_type": m.get("media_type"),
            "product_type": m.get("product_type") or "",
            "caption_text": ((m.get("caption") or {}).get("text") or ""),
            "taken_at": m.get("taken_at"),
            "like_count": m.get("like_count"),
            "comment_count": m.get("comment_count"),
            "play_count": m.get("play_count") or m.get("view_count"),
            "image_url": (((m.get("image_versions2") or {}).get("candidates") or [{}])[0].get("url")),
            "video_url": ((m.get("video_versions") or [{}])[0].get("url")),
            "video_thumbnail": (((m.get("image_versions2") or {}).get("candidates") or [{}])[0].get("url")),
            "carousel": [{
                "image_url": (((k.get("image_versions2") or {}).get("candidates") or [{}])[0].get("url")),
                "video_url": ((k.get("video_versions") or [{}])[0].get("url")),
            } for k in kids],
            "comments_page": [e.get("node") or {}
                              for e in ((node.get("comments_connection") or {}).get("edges")) or []],
            "comments_cursor": ((node.get("comments_connection") or {}).get("page_info") or {}).get("end_cursor"),
            "usertags": usertags,
        }
        return out

    # ---------------- guest GraphQL pagination (/api/graphql) ----------------

    GRAPHQL_URL = "https://www.instagram.com/api/graphql"
    DOC_POSTS_PAGE = "27553725110923321"     # ProfilePostsTabContentQuery (legacy, rate-limited for guests)
    DOC_POSTS_CONNECTION_PAGE = "27389614800735091"  # PostsTabContentQuery_connection (what the browser uses)
    DOC_COMMENTS_PAGE = "27659279553772821"  # PostCommentsPaginationQuery

    def _gql(self, page_html: str, page_url: str, route: str,
             friendly_name: str, doc_id: str, variables: dict,
             pacer: Optional[AdaptivePacer] = None) -> Optional[dict]:
        """POST one page-fetch to /api/graphql exactly like the web app's
        Relay runtime (comet form params + browser headers). page_html is the
        HTML the session loaded most recently (source of lsd/csrf/rev).
        pacer picks the lane: the post pacer (default) or the comment pacer."""
        self._warm()
        csrf = self._s.cookies.get("csrftoken")
        lsd = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', page_html)
        lsd = lsd.group(1) if lsd else csrf
        if not csrf or not lsd:
            return None
        rev = re.search(r'"client_revision":(\d+)', page_html)
        rev = rev.group(1) if rev else "1047337441"
        form = {
            "av": "0", "__d": "www", "__user": "0", "__a": "1",
            "__req": "g", "__hs": "20707.HYP:instagram_web_pkg.2.1...0",
            "dpr": "1", "__ccg": "EXCELLENT", "__rev": rev,
            "__s": "x", "__comet_req": "7", "lsd": lsd,
            "jazoest": "22349", "__spin_r": rev, "__spin_b": "trunk",
            "__spin_t": str(int(datetime.now(timezone.utc).timestamp())),
            "__crn": route,
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": friendly_name,
            "server_timestamps": "true",
            "variables": json.dumps(variables, separators=(",", ":")),
            "doc_id": doc_id,
        }
        (pacer or _GUEST_PACER).wait()
        r = self._s.post(self.GRAPHQL_URL,
                         headers={"accept": "*/*",
                                  "content-type": "application/x-www-form-urlencoded",
                                  "origin": "https://www.instagram.com",
                                  "referer": page_url,
                                  "x-asbd-id": "359341",
                                  "x-csrftoken": csrf,
                                  "x-fb-friendly-name": friendly_name,
                                  "x-fb-lsd": lsd,
                                  "x-ig-app-id": self.UA_APP_ID,
                                  "x-ig-max-touch-points": "2"},
                         data=form, timeout=30)
        if r.status_code != 200:
            (pacer or _GUEST_PACER).throttle()
            return None
        try:
            d = r.json()
        except Exception:
            (pacer or _GUEST_PACER).throttle()
            return None
        # a null-lookup 200 can be the IP gate answering politely — treat it
        # like pushback so the pacer eases off instead of hammering the wall
        if isinstance(d, dict) and not d.get("data"):
            (pacer or _GUEST_PACER).throttle()
            return None
        (pacer or _GUEST_PACER).success()
        return d

    @staticmethod
    def _wrap_cursor(cursor: str) -> str:
        """Comment pagination expects the cursor JSON-wrapped."""
        return json.dumps({"is_server_cursor_inverse": True,
                           "server_cursor": cursor})

    def all_shortcodes(self, username: str, profile: dict,
                       limit: int = 0) -> list:
        """Every public post shortcode. The profile HTML preloads the first
        ~12 posts plus an end_cursor; from there the browser's
        PolarisLoggedOutDesktopWWWProfilePostsTabContentQuery_connection query
        (doc_id keyed by the profile's connection id) serves each next page.
        That query honors large page sizes from anonymous clients (tested
        first=250), so the whole list walk costs single-digit requests. The
        older username-keyed ProfilePostsTabContentQuery doc_id is
        hard rate-limited for anonymous clients, so it is only a fallback."""
        html = (getattr(self, "_last_profile_html", "")
                or f'{{"client_revision":{profile.get("rev") or 1047337441}}}')
        seen = set()
        codes = list(profile.get("shortcodes") or [])
        seen.update(codes)
        cursor = profile.get("posts_cursor")
        if not cursor and codes:
            # tolerate sjs-parse misses: edge cursors sit close to each
            # POLARIS_<pk> edge id in the preloaded payload
            m = re.findall(r'"id":"POLARIS_\d+".{0,120}?"cursor":"([^"]+)"', html)
            if m:
                cursor = m[-1]
        conn_id = None
        xm = re.search(r'"all_media_count":null,"id":"(17\d{12,16})"', html)
        if xm:
            conn_id = xm.group(1)
        elif profile.get("id"):
            conn_id = str(profile["id"])
        use_connection_query = bool(cursor and conn_id)
        if not use_connection_query:
            log.warning("post-list: no preloaded cursor/connection id — "
                        "falling back to username-keyed query")
        failed_pages = 0
        while limit == 0 or len(codes) < limit:
            d = None
            # A page fetch can fail transiently (rate gate / polite-null from
            # the IP gate) — retry a few times with long backoff before giving
            # up. A silent early break here meant the archive reported
            # "Finished" with only part of the post list. A hard 500 usually
            # means the page size exceeds the endpoint ceiling — halve and
            # retry so a future ceiling change self-heals instead of dying.
            page_size = max(12, min(int(globals().get("GUEST_LIST_PAGE_SIZE", 750)), 900))
            for attempt in range(5):
                if use_connection_query:
                    d = self._gql(html, f"https://www.instagram.com/{username}/",
                                  "comet.igweb.PolarisLoggedOutDesktopWWWProfileRoute",
                                  "PolarisLoggedOutDesktopWWWProfilePostsTabContentQuery_connection",
                                  self.DOC_POSTS_CONNECTION_PAGE,
                                  {"after": cursor, "first": page_size, "id": conn_id})
                    if not d and page_size > 12:
                        # halve once per failed attempt; a 500 from an oversized
                        # page is indistinguishable from other errors here, but
                        # retrying smaller is always safe
                        page_size = max(12, page_size // 2)
                else:
                    d = self._gql(html, f"https://www.instagram.com/{username}/",
                                  "comet.igweb.PolarisLoggedOutDesktopWWWProfileRoute",
                                  "PolarisLoggedOutDesktopWWWProfilePostsTabContentQuery",
                                  self.DOC_POSTS_PAGE,
                                  {"after": cursor, "first": 12, "username": username,
                                   "is_post_tab_loaded": True})
                if d:
                    break
                wait = 15.0 * (attempt + 1)
                log.warning("post-list page failed (after=%s, attempt %d, "
                            "page_size=%d) — backing off %.0fs",
                            cursor, attempt + 1, page_size, wait)
                time.sleep(wait)
            if not d:
                failed_pages += 1
                log.error("post-list pagination gave up after retries at %d "
                          "codes (cursor=%s) — the run will be INCOMPLETE",
                          len(codes), cursor)
                raise IgError(
                    f"Post list incomplete: Instagram stopped serving pages "
                    f"at {len(codes)} posts (rate-gated). Wait a bit, then run "
                    f"the archive again to pick up the rest.")
            u = ((d.get("data") or {}).get("xig_user_by_username")) or {}
            conn = (u.get("polaris_ordered_timeline_connection")
                    or ((d.get("data") or {}).get("node") or {})
                    .get("polaris_ordered_timeline_connection")) or {}
            edges = conn.get("edges") or []
            if not edges:
                break
            for e in edges:
                code = (e.get("node") or {}).get("code")
                if code and code not in seen:
                    seen.add(code)
                    codes.append(code)
            pi = conn.get("page_info") or {}
            cursor = pi.get("end_cursor")
            if not (pi.get("has_next_page") and cursor):
                break
        if limit and len(codes) > limit:
            codes = codes[:limit]
        return codes

    def _comment_pages(self, shortcode: str, post: dict,
                       max_pages: int = MAX_COMMENT_PAGES):
        """Yield comment batches: the page-embedded first batch, then
        PostCommentsPaginationQuery pages (wrapped cursor). max_pages 0 = all
        (capped by MAX_COMMENT_PAGES by default so one mega-post can't pin a
        worker for the rest of the run). Generator so callers can upsert/tick
        per page instead of waiting for the whole walk (deep posts can take
        minutes)."""
        first = list(post.get("comments_page") or [])
        if first:
            yield first
        cursor = post.get("comments_cursor")
        pk = str(post["pk"])
        pages = 0
        prev_after = None
        seen = {c.get("pk") for c in first if isinstance(c, dict)}
        html = (getattr(self, "_last_post_html", "")
                or '{"client_revision":1047337441}')
        while cursor and (max_pages == 0 or pages < max_pages):
            # the GraphQL form needs the page's LSD token — reuse the HTML the
            # session fetched for this post (stored by post())
            # page-embedded cursors are raw server cursors; API-returned ones
            # arrive already JSON-wrapped — pass through whatever we got
            after = cursor if cursor.startswith("{") else self._wrap_cursor(cursor)
            if after == prev_after:
                # server keeps handing back the same cursor — it will never
                # advance; stop instead of looping on it forever
                break
            prev_after = after
            d = self._gql(html, f"https://www.instagram.com/p/{shortcode}/",
                          "comet.igweb.PolarisLoggedOutDesktopWWWPostRoute",
                          "PolarisLoggedOutDesktopWWWPostCommentsPaginationQuery",
                          self.DOC_COMMENTS_PAGE,
                          {"after": after, "first": 24, "media_id": pk},
                          pacer=_GUEST_COMMENT_PACER)
            if not d:
                break
            media = ((d.get("data") or {}).get("xig_polaris_media")) or {}
            conn = media.get("comments_connection") or {}
            edges = conn.get("edges") or []
            if not edges:
                break
            batch = []
            for e in edges:
                n = e.get("node") or {}
                if n.get("pk") and n["pk"] not in seen:
                    seen.add(n["pk"])
                    batch.append(n)
            if batch:
                yield batch
            pages += 1
            cursor = (conn.get("page_info") or {}).get("end_cursor")
            if not (conn.get("page_info") or {}).get("has_next_page"):
                break

    def post_comments(self, shortcode: str, post: dict,
                      max_pages: int = MAX_COMMENT_PAGES, tick=None) -> list:
        """ALL comments of a public post as one list (see _comment_pages).
        tick(fetched, page), when given, fires after every fetched page so
        callers keep a live activity tile during long pagination walks."""
        out = []
        for batch in self._comment_pages(shortcode, post, max_pages):
            out.extend(batch)
            if tick:
                tick(len(out), len(out) // 24 + 1)
        return out

    def profile_posts(self, username: str) -> Optional[dict]:
        """Post list beyond the first 12 via web_profile_info. Rate-gated by
        Instagram; returns None when gated (caller falls back)."""
        self._warm()
        r = self._s.get("https://www.instagram.com/api/v1/users/web_profile_info/",
                        params={"username": username},
                        headers={"x-ig-app-id": self.UA_APP_ID, "accept": "*/*",
                                 "x-requested-with": "XMLHttpRequest",
                                 "referer": f"https://www.instagram.com/{username}/",
                                 "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors",
                                 "Sec-Fetch-Site": "same-origin"}, timeout=30)
        if r.status_code != 200:
            return None
        try:
            u = r.json()["data"]["user"]
        except Exception:
            return None
        media = u.get("edge_owner_to_timeline_media") or {}
        posts = []
        for e in media.get("edges") or []:
            n = e.get("node") or {}
            code = n.get("shortcode")
            if code:
                posts.append({"code": code, "pk": str(n.get("id") or "").split("_")[0]})
        return {"id": u.get("id"), "is_private": u.get("is_private"),
                "posts": posts, "has_more": (media.get("page_info") or {}).get("has_next_page")}


class IgError(Exception):
    """User-facing error that can be shown directly in the web UI."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso(dt) -> Optional[str]:
    """Normalize datetimes, epoch seconds, or ISO strings to ISO UTC.
    The private API returns created_at as an int epoch, not a datetime."""
    if dt is None:
        return None
    if isinstance(dt, (int, float)):
        dt = datetime.fromtimestamp(dt, tz=timezone.utc)
    elif isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            return dt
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
        self.client.delay_range = [0.3, 1.0]  # light delay; parallelism handled per-thread
        self.client.request_timeout = REQUEST_TIMEOUT
        if os.path.exists(self.session_path):
            try:
                self.client.load_settings(self.session_path)
            except Exception:  # corrupted/legacy session file -> ignore, re-login
                pass

    # ---------------- per-thread clients ----------------

    def _thread_client(self) -> Client:
        """A Client bound to this worker thread, loaded with the saved session.
        instagrapi keeps per-request state on the client, so concurrent jobs
        must not share one instance."""
        cl = getattr(_tls, "client", None)
        if cl is None:
            cl = Client()
            cl.delay_range = [0.3, 1.0]
            cl.request_timeout = REQUEST_TIMEOUT
            if os.path.exists(self.session_path):
                try:
                    cl.load_settings(self.session_path)
                except Exception:
                    pass
            _tls.client = cl
        return cl

    # ---------------- session ----------------

    def _guest_client(self) -> Client:
        """An anonymous client for public pages (no session needed).
        NOTE: the private app API now rejects anonymous clients outright
        (login_required on every call), so real guest work happens in
        WebGuest below; this client only exists for interface compat."""
        c = Client()
        c.delay_range = [1, 3]
        c.request_timeout = REQUEST_TIMEOUT
        return c

    def _thread_guest(self) -> WebGuest:
        """A WebGuest per worker thread. WebGuest wraps a curl_cffi session
        with per-request cookie state, so concurrent jobs must not share one
        instance (same reason _thread_client exists for the session path)."""
        g = getattr(_tls, "guest", None)
        if g is None:
            g = WebGuest()
            _tls.guest = g
        return g

    def _guest_post(self, source_id: str, pk: str, progress=None) -> Optional[dict]:
        """Full media dict for one archived post via the guest web path.
        Resolves the shortcode from the DB (the web needs the code, not the
        numeric pk), then fetches the public post page.
        Returns a _WebMedia, or None when the post is gone/private."""
        shortcode = self._shortcode_of(source_id, f"ig:{pk}")
        if not shortcode:
            return None
        g = self._thread_guest()
        d = g.post(shortcode)
        if d is None:
            return None
        return InstagramArchiver._WebMedia(d)

    def _guest_comment_sweep(self, source_id: str, pk: str, tick=None,
                             cancel: IsCancelledFn = NO_CANCEL) -> int:
        """Upsert every public comment of one post via the guest web path.
        Returns how many comments were new."""
        shortcode = self._shortcode_of(source_id, f"ig:{pk}")
        if not shortcode:
            return 0
        g = self._thread_guest()
        d = g.post(shortcode)
        if d is None:
            return 0
        comments = d.get("comments_page") or []
        fetched = len(comments)
        try:
            # upsert + tick PER PAGE so the watchdog sees steady progress on
            # deep walks (a 5.8k-comment post takes minutes of pagination)
            new_count = 0
            for batch in g._comment_pages(shortcode, d):
                new_count += self._upsert_raw_comments(source_id, pk, batch)
                fetched += len(batch)
                if tick:
                    tick(fetched, fetched // 24 + 1)
            if not new_count and comments:
                # ensure the embedded first page is persisted even when the
                # walk found nothing new
                new_count = self._upsert_raw_comments(source_id, pk, comments)
            return new_count
        except Exception as e:
            log.warning("guest comment pagination %s failed: %s", pk, e)
        if tick:
            tick(fetched, 1)
        return self._upsert_raw_comments(source_id, pk, comments)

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
        # the saved session file holds cookies/device state but not the
        # username, so keep it in a sidecar file written at login
        sidecar = self.session_path + ".user"
        if os.path.exists(sidecar):
            try:
                with open(sidecar, "r", encoding="utf-8") as f:
                    u = f.read().strip()
                    if u:
                        return u
            except Exception:
                pass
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
        try:
            with open(self.session_path + ".user", "w", encoding="utf-8") as f:
                f.write(username)
        except Exception:
            pass
        return self.session_user() or username

    def logout(self) -> None:
        """Discard the saved session and reset every cached client.
        The new login flow never deletes archived data — this only clears
        credentials."""
        # best-effort server-side logout so the session token is invalidated
        try:
            if self.is_logged_in():
                self.client.logout()
        except Exception:
            pass
        for cl in (self.client, getattr(self, "_active", None)):
            if cl is not None:
                try:
                    cl.set_uuids(None)
                except Exception:
                    pass
        self.client = Client()
        self.client.delay_range = [0.3, 1.0]
        self.client.request_timeout = REQUEST_TIMEOUT
        self._active = None
        if hasattr(_tls, "client"):
            del _tls.client
        try:
            os.remove(self.session_path)
        except FileNotFoundError:
            pass
        try:
            os.remove(self.session_path + ".user")
        except FileNotFoundError:
            pass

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
                     guest: bool = False, activity=None,
                     cancel: IsCancelledFn = NO_CANCEL) -> dict:
        # Guest mode: archive via the public web (no account association).
        # Logged-out with no guest flag also uses it as a fallback.
        if guest or not self.is_logged_in():
            return self._archive_user_web(username, amount, progress,
                                          activity=activity, cancel=cancel)
        self._active = self.client
        try:
            self.client.account_info()
        except LoginRequired as e:
            raise IgError(
                "Instagram session expired. Open Settings and log in again."
            ) from e
        cl = self._active

        progress(2, f"Looking up @{username}\u2026")
        try:
            user_id = cl.user_id_from_username(username)
            user = cl.user_info(user_id)
        except Exception as e:
            raise IgError(f"Could not load profile @{username}: {e}") from e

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

        stats = self._archive_posts_parallel(
            source_id, medias, progress, base=6.0, span=84.0,
            label=f"Archiving @{username}", activity=activity, cancel=cancel)

        conn = db.get_conn(self.data_dir, source_id)
        conn.execute(
            "UPDATE sources SET last_refreshed = ? WHERE id = ?",
            (_utcnow(), source_id),
        )
        conn.commit()
        skipped = stats["failed"]
        progress(100, f"Archived {total - skipped}/{total} posts for @{username}"
                 + (f" ({skipped} skipped)" if skipped else ""))
        return {"source_id": source_id, "posts": total - skipped,
                "new_posts": stats["archived"], "new_comments": stats["new_comments"]}

    # ---------------- guest (public web) archiving ----------------

    def _guest(self) -> WebGuest:
        g = getattr(self, "_webguest", None)
        if g is None:
            g = WebGuest()
            self._webguest = g
        return g

    class _WebMedia:
        """Duck-typed stand-in for instagrapi's Media model, built from a
        public web post dict so _archive_post/_download_media work unchanged."""

        def __init__(self, d: dict):
            self._d = d
            mt = d.get("media_type")
            self.pk = int(d["pk"])
            self.code = d.get("code")
            self.media_type = {1: IMAGE, 2: VIDEO, 8: ALBUM}.get(mt, mt or IMAGE)
            self.product_type = d.get("product_type") or ""
            self.caption_text = d.get("caption_text") or ""
            from datetime import datetime, timezone as _tz
            ta = d.get("taken_at")
            self.taken_at = (datetime.fromtimestamp(ta, tz=_tz.utc)
                             if isinstance(ta, (int, float)) else ta)
            self.like_count = d.get("like_count")
            self.comment_count = d.get("comment_count")
            self.view_count = d.get("play_count")
            self.is_video = self.media_type == VIDEO
            self.thumbnail_url = d.get("image_url")
            self.video_url = d.get("video_url")
            # tagged users from the public post payload (user.tags on the node)
            from types import SimpleNamespace
            self.usertags = [SimpleNamespace(user=SimpleNamespace(
                                 username=(t.get("user") or {}).get("username"),
                                 full_name=(t.get("user") or {}).get("full_name")),
                             x=t.get("x"), y=t.get("y"))
                             for t in (d.get("usertags") or [])]
            self.mentions = []
            self.resources = []
            for i, k in enumerate(d.get("carousel") or []):
                from types import SimpleNamespace
                self.resources.append(SimpleNamespace(
                    video_url=k.get("video_url"),
                    thumbnail_url=k.get("image_url")))

    def _archive_user_web(self, username: str, amount: int,
                          progress: ProgressFn, activity=None,
                          cancel: IsCancelledFn = NO_CANCEL) -> dict:
        """Archive a public page without any login. Posts come from the
        profile page HTML (first ~12) plus web_profile_info pagination when
        Instagram isn't rate-gating it. amount=0 means all posts."""
        g = self._guest()
        progress(2, f"Looking up @{username} (guest/web)\u2026")
        prof = g.profile(username)
        uid = prof["id"]
        source_id = f"ig:{uid}"

        # source row (skip profile pic download failure safely)
        from types import SimpleNamespace
        self._save_source(source_id, SimpleNamespace(
            pk=uid, username=prof["username"], full_name=prof["username"],
            profile_pic_url=prof["profile_pic_url"], follower_count=prof["followers"],
            following_count=prof["following"], media_count=prof["media_count"],
            is_private=False, biography=None))

        codes = list(prof["shortcodes"])
        # extend past the first page via ProfilePostsTabContentQuery pagination
        if amount == 0 or amount > len(codes):
            progress(5, "Fetching full post list (guest pagination)\u2026")
            try:
                codes = g.all_shortcodes(username, prof, limit=amount or 0)
            except IgError:
                raise  # incomplete post list — do NOT archive a partial run
            except Exception as e:
                log.warning("guest post-list pagination failed: %s", e)
        if amount and amount > 0:
            codes = codes[:amount]
        if not codes:
            progress(100, f"No posts found for @{username}")
            return {"source_id": source_id, "posts": 0, "new_comments": 0}
        # if the profile advertises more posts than pagination found, say so
        # up front instead of letting the run "finish" deceptively complete
        media_count = prof.get("media_count") or 0
        if media_count and amount == 0 and len(codes) < media_count * 0.95:
            log.warning("post list found %d of %d advertised posts — run may "
                        "be incomplete", len(codes), media_count)
            progress(6, f"WARNING: post list found {len(codes)} of "
                        f"{media_count} advertised posts")

        total = len(codes)
        stats = {"archived": 0, "failed": 0, "new_comments": 0}
        lock = threading.Lock()
        done = 0
        failed_codes: list = []

        def work(code):
            _check_cancel(cancel)
            if activity:
                activity(code, f"post {code}: fetching (guest)")
            try:
                # per-thread guest session: a shared WebGuest mutates cookie
                # and page-context state across workers (the "media +
                # comments" tile stalling and the watchdog killing the run
                # was one symptom of that)
                g = self._thread_guest()
                d = g.post(code)
                if d is None:
                    with lock:
                        failed_codes.append(code)
                    return {"archived": 0, "failed": 1, "new_comments": 0}
                m = InstagramArchiver._WebMedia(d)
                if activity:
                    activity(code, f"post {code}: media + comments")

                # deep comment pagination via /api/graphql (all pages)
                def walk_tick(fetched, page=None):
                    if activity:
                        activity(code, f"post {code}: {fetched} comments fetched")

                try:
                    all_comments = g.post_comments(code, d, tick=walk_tick)
                    d["comments_page"] = all_comments
                except Exception as e:
                    log.warning("guest comment pagination %s failed: %s", code, e)

                def tick(fetched, page=None):
                    if activity:
                        activity(code, f"post {code}: {fetched} comments fetched")

                res = self._archive_post(source_id, m, download=True,
                                         client=None, cancel=cancel, tick=tick,
                                         guest_comments=d.get("comments_page") or [])
                return {"archived": 1, "failed": 0, "new_comments": res["new_comments"]}
            except JobCancelled:
                raise
            except Exception as e:
                log.warning("guest archive %s failed: %s", code, e)
                return {"archived": 0, "failed": 1, "new_comments": 0}
            finally:
                if activity:
                    activity(code, None)

        with ThreadPoolExecutor(max_workers=_live_workers()) as pool:
            futures = [pool.submit(work, c) for c in codes]
            for fut in as_completed(futures):
                r = fut.result()
                with lock:
                    stats["archived"] += r["archived"]
                    stats["failed"] += r["failed"]
                    stats["new_comments"] += r["new_comments"]
                    done += 1
                    progress(6.0 + 90.0 * done / max(total, 1),
                             f"Archiving @{username} (guest): {done}/{total}")

        conn = db.get_conn(self.data_dir, source_id)
        conn.execute("UPDATE sources SET last_refreshed = ? WHERE id = ?",
                     (_utcnow(), source_id))
        conn.commit()
        skipped = stats["failed"]
        # A large failure rate with an otherwise healthy list walk means
        # Instagram is login-walling post pages (is_from_rle) — say so.
        if skipped and skipped >= total * 0.2 and failed_codes:
            raise IgError(
                f"Only {total - skipped}/{total} posts could be fetched — "
                f"Instagram is redirecting guest post pages to a login wall "
                f"from this IP. Log in in Settings and run again; already-"
                f"archived posts are kept.")
        progress(100, f"Archived {total - skipped}/{total} posts for @{username}"
                 + (f" ({skipped} skipped)" if skipped else ""))
        return {"source_id": source_id, "posts": total - skipped,
                "new_posts": stats["archived"], "new_comments": stats["new_comments"]}

    def refresh_post(self, source_id: str, pk: str, progress: ProgressFn = NOOP,
                     activity=None, cancel: IsCancelledFn = NO_CANCEL) -> dict:
        """Refresh exactly one post: live counts, media, and a full comment
        sweep. pk may be bare or 'ig:<pk>'."""
        pk = str(pk).split(":", 1)[-1]
        conn = db.get_conn(self.data_dir, source_id)
        source = db.get_source(conn, source_id)
        if source is None or source["platform"] != "instagram":
            raise IgError("Source not found")
        if self.is_logged_in():
            cl = self.client
            try:
                cl.account_info()
            except LoginRequired as e:
                raise IgError(
                    "Instagram session expired. Open Settings and log in again."
                ) from e
        else:
            cl = None  # guest path below — no private-API client at all
        self._active = cl

        m = None
        if cl is not None:
            progress(5, f"Fetching post {pk}\u2026")
            try:
                m = cl.media_info(int(pk))
            except Exception as e:
                log.warning("media_info %s failed (%s) — trying guest path", pk, e)
                m = None
        if m is None:
            # Guest/web path: fetch the public post page (no login).
            progress(5, f"Fetching post {pk} (guest/web)\u2026")
            shortcode = self._shortcode_of(source_id, f"ig:{pk}")
            if not shortcode:
                raise IgError(f"No archived permalink for post {pk}")
            g = self._thread_guest()
            d = g.post(shortcode)
            if d is None:
                raise IgError(f"Could not fetch post {pk} (private or deleted?)")
            # deep comment pagination via /api/graphql (all pages)
            try:
                d["comments_page"] = g.post_comments(shortcode, d)
            except Exception as e:
                log.warning("guest comment pagination %s failed: %s", pk, e)
            m = InstagramArchiver._WebMedia(d)
            guest_comments = d.get("comments_page") or []
        else:
            guest_comments = None

        def tick(fetched, page=None):
            if activity:
                msg = (f"post {pk}: {fetched} comments fetched"
                       + (f" (page {page})" if page else ""))
                activity(pk, msg)

        progress(30, f"Archiving post {pk} (media + comments)\u2026")
        self._archive_post(source_id, m, download=True, client=cl,
                           cancel=cancel, tick=tick,
                           guest_comments=guest_comments)
        conn.execute(
            "UPDATE sources SET last_refreshed = ? WHERE id = ?",
            (_utcnow(), source_id),
        )
        conn.commit()
        progress(100, f"Post {pk} refreshed")
        return {"source_id": source_id, "posts": 1}

    def _archive_posts_parallel(self, source_id: str, medias: list,
                                progress: ProgressFn, base: float, span: float,
                                label: str, activity=None,
                                cancel: IsCancelledFn = NO_CANCEL) -> dict:
        """Archive a batch of posts with a thread pool (MAX_WORKERS workers,
        each with its own client). Returns {'archived', 'failed', 'new_comments'}.
        Each worker's current post is reported through `activity` so the UI
        can show live per-post tiles instead of one opaque counter."""
        total = len(medias)
        stats = {"archived": 0, "failed": 0, "new_comments": 0}
        lock = threading.Lock()
        done = 0

        def work(m):
            _check_cancel(cancel)
            pk = str(_a(m, "pk"))
            if activity:
                activity(pk, f"post {pk}: media + comments")
            cl = self._thread_client() if self.is_logged_in() else self._guest_client()
            try:
                def tick(fetched, page=None):
                    if activity:
                        msg = (f"post {pk}: {fetched} comments fetched"
                               + (f" (page {page})" if page else ""))
                        activity(pk, msg)
                res = self._archive_post(source_id, m, download=True, client=cl,
                                         cancel=cancel, tick=tick)
                if activity:
                    activity(pk, None)
                return res
            except JobCancelled:
                if activity:
                    activity(pk, None)
                raise
            except Exception as e:
                log.warning("post %s failed: %s", _a(m, "pk"), e)
                if activity:
                    activity(pk, f"post {pk}: FAILED — {str(e)[:60]}")
                    # leave the failed tile up briefly via the message; next
                    # progress tick clears it below

                return {"error": str(e)}

        with ThreadPoolExecutor(max_workers=_live_workers()) as pool:
            futures = {pool.submit(work, m): m for m in medias}
            for fut in as_completed(futures):
                res = fut.result()
                with lock:
                    done += 1
                    if isinstance(res, dict) and res.get("error"):
                        stats["failed"] += 1
                    else:
                        stats["archived"] += 1
                        stats["new_comments"] += res.get("new_comments", 0)
                    progress(base + span * done / total,
                             f"{label}: {done}/{total} posts"
                             + (f" \u2014 {stats['failed']} failed" if stats["failed"] else ""))
            if activity:
                activity("_all", None)  # clear any leftover (failed) tiles
        return stats

    def refresh_user(self, source_id: str, progress: ProgressFn = NOOP,
                     activity=None, cancel: IsCancelledFn = NO_CANCEL,
                     only: Optional[List[str]] = None,
                     exclude: Optional[List[str]] = None) -> dict:
        conn = db.get_conn(self.data_dir, source_id)
        source = db.get_source(conn, source_id)
        if source is None or source["platform"] != "instagram":
            raise IgError("Source not found")

        # Reuse a saved session when we have one; fall back to guest mode
        # otherwise (public pages only).
        if self.is_logged_in():
            cl = self.client
            try:
                cl.account_info()
            except LoginRequired:
                cl = None  # session expired — degrade to guest, don't fail
        else:
            cl = None
        self._active = cl

        # All archived posts — refresh covers everything, not a fixed window.
        # Optional selection: only=[] is "all"; exclude drops specific ones.
        rows = conn.execute(
            """SELECT external_id, like_count, comment_count
               FROM posts WHERE source_id = ? ORDER BY taken_at DESC""",
            (source_id,),
        ).fetchall()
        all_pks = [r["external_id"] for r in rows]
        if only:
            wanted = {str(x).split(":", 1)[-1] for x in only}
            all_pks = [p for p in all_pks if p in wanted]
        if exclude:
            skip = {str(x).split(":", 1)[-1] for x in exclude}
            all_pks = [p for p in all_pks if p not in skip]

        # --- 1. Bulk integrity: re-hash local files at high concurrency ---
        ok, repaired_files = integrity.verify_source(
            conn, self.data_dir, source_id,
            progress=progress, base=2.0, total_steps=8.0)

        # --- 2. Bulk count diff: live like/comment totals vs archived ones.
        # One cheap media_info call per post; only posts whose counts changed
        # (or whose media needs repair) get the full refresh treatment. ---
        live_counts = self._bulk_live_counts(source_id, all_pks, progress,
                                             base=10.0, span=48.0)
        stale = []
        for r in rows:
            pk = r["external_id"]
            lc = live_counts.get(pk)
            if lc is None:
                continue  # media_info failed; fall through to full refresh below
            if (lc["like_count"] != r["like_count"]
                    or lc["comment_count"] != r["comment_count"]):
                stale.append(pk)
        # posts with cleared (corrupt/missing) media always need re-download
        cleared = {r["post_id"].split(":", 1)[1] for r in conn.execute(
            """SELECT DISTINCT mf.post_id FROM media_files mf
               JOIN posts p ON p.id = mf.post_id
               WHERE p.source_id = ? AND mf.local_path IS NULL""",
            (source_id,),
        ).fetchall()}
        for pk in cleared:
            if pk not in stale:
                stale.append(pk)
        # posts that had no live data at all (fetch failed) — refresh fully
        for pk in all_pks:
            if live_counts.get(pk) is None and pk not in stale:
                stale.append(pk)

        progress(60, f"{len(stale)} of {len(all_pks)} posts changed since archive")

        # --- 3. Full refresh of changed posts, in parallel ---
        repaired_count = 0
        if stale:
            medias = []
            def fetch_media(pk):
                if activity:
                    activity(f"i{pk}", f"post {pk}: fetching info")
                wcl = self._thread_client() if self.is_logged_in() else None
                try:
                    if wcl is not None:
                        return wcl.media_info(int(pk))
                    return self._guest_post(source_id, pk)
                except Exception as e:
                    log.warning("media_info %s failed: %s", pk, e)
                    return None
                finally:
                    if activity:
                        activity(f"i{pk}", None)
            # must stay inside `if stale:` — pool.map(fetch_media, ...) resolves
            # the local name eagerly, so running it with an empty `stale`
            # raised "local variable 'fetch_media' referenced before
            # assignment" on every refresh where nothing had changed.
            with ThreadPoolExecutor(max_workers=_live_workers()) as pool:
                for m in pool.map(fetch_media, stale):
                    if m is not None:
                        medias.append(m)
            stats = self._archive_posts_parallel(
                source_id, medias, progress, base=60.0, span=25.0,
                label="Refreshing changed", activity=activity, cancel=cancel)
            repaired_count = stats["failed"]

        _check_cancel(cancel)

        # --- 4. Comment sweep for EVERY archived post (parallel) ---
        new_comments = self._refresh_all_comments_parallel(
            source_id, all_pks, progress, base=85.0, span=13.0, activity=activity,
            cancel=cancel)

        conn.execute(
            "UPDATE sources SET last_refreshed = ? WHERE id = ?",
            (_utcnow(), source_id),
        )
        conn.commit()
        msg = (f"Refresh complete \u2014 {new_comments} new comment(s), "
               f"{len(stale)}/{len(all_pks)} posts updated")
        if repaired_files:
            msg += f" \u2014 {repaired_files} file(s) repaired"
        progress(100, msg)
        return {"source_id": source_id, "posts": len(all_pks),
                "new_comments": new_comments, "repaired_media": repaired_files}

    def _bulk_live_counts(self, source_id: str, pks: list, progress: ProgressFn,
                          base: float, span: float) -> dict:
        """One cheap media_info call per post, in parallel; returns
        {pk: {'like_count', 'comment_count'}} (missing entry = fetch failed)."""
        out = {}
        done = 0
        total = len(pks)
        lock = threading.Lock()

        def work(pk):
            # Counts stay on the authenticated session when available (cheap,
            # low-risk calls); logged out we read them off the public post page.
            wcl = self._thread_client() if self.is_logged_in() else None
            try:
                if wcl is not None:
                    m = wcl.media_info(int(pk))
                    self._backfill_poster(source_id, pk, m)
                    return pk, {"like_count": _a(m, "like_count"),
                                "comment_count": _a(m, "comment_count")}
                gm = self._guest_post(source_id, pk)
                if gm is None:
                    return pk, None
                return pk, {"like_count": _a(gm, "like_count"),
                            "comment_count": _a(gm, "comment_count")}
            except Exception as e:
                log.warning("live counts %s failed: %s", pk, e)
                return pk, None

        with ThreadPoolExecutor(max_workers=_live_workers()) as pool:
            for pk, counts in pool.map(work, pks):
                if counts is not None:
                    out[pk] = counts
                with lock:
                    done += 1
                    progress(base + span * done / max(total, 1),
                             f"Comparing counts {done}/{total}")
        return out

    # ---------------- unauthenticated embed source ----------------

    _EMBED_RE = re.compile(r'"contextJSON"\s*:\s*"')

    def embed_media_info(self, shortcode: str) -> Optional[dict]:
        """Fetch post data via the PUBLIC embed page — no login, no session,
        no association with any account. Works for public posts only.
        Returns {video_url, display_url, like_count, comment_count, ...} or None."""
        try:
            r = httpx.get(
                f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                         "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 "
                         "Safari/537.36",
                         "Accept-Language": "en-US,en;q=0.9",
                         "Referer": "https://www.instagram.com/"},
                timeout=30, follow_redirects=True)
            if r.status_code != 200 or "contextJSON" not in r.text:
                return None
            m = self._EMBED_RE.search(r.text)
            if not m:
                return None
            decoder = json.JSONDecoder()
            obj_text, _ = decoder.raw_decode(r.text[m.end() - 1:])
            data = obj_text if isinstance(obj_text, dict) else json.loads(obj_text)
            gql = (data.get("gql_data") or {}).get("shortcode_media") or {}
            if not gql:
                return None
            return {
                "video_url": _s(gql.get("video_url")),
                "display_url": _s(gql.get("display_url")),
                "thumbnail_src": _s(gql.get("thumbnail_src")),
                "like_count": ((gql.get("edge_liked_by") or {}).get("count")),
                "comment_count": ((gql.get("edge_media_to_comment") or {}).get("count")),
                "video_view_count": gql.get("video_view_count"),
                "owner_username": (gql.get("owner") or {}).get("username"),
                "is_video": bool(gql.get("is_video")),
            }
        except Exception as e:
            log.warning("embed fetch %s failed: %s", shortcode, e)
            return None

    def _shortcode_of(self, source_id: str, post_id: str) -> Optional[str]:
        conn = db.get_conn(self.data_dir, source_id)
        row = conn.execute("SELECT permalink FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not row or not row["permalink"]:
            return None
        return row["permalink"].rstrip("/").split("/")[-1] or None

    def _backfill_poster(self, source_id: str, pk, m) -> None:
        """Give video rows a poster image if they don't have one (older rows
        from before poster support). Cheap: only touches posts missing it.
        Posters live inside the post's own folder: media/<source>/<pk>/."""
        conn = db.get_conn(self.data_dir, source_id)
        if _a(m, "media_type") != VIDEO:
            return
        rows = conn.execute(
            """SELECT id, poster_path FROM media_files
               WHERE post_id = ? AND poster_path IS NULL""",
            (f"ig:{pk}",),
        ).fetchall()
        if not rows:
            return
        poster_url = _s(_a(m, "thumbnail_url"))
        if not poster_url:
            return
        dest = os.path.join(self.media_dir, _safe_dir(source_id), str(pk))
        for r in rows:
            try:
                rel, _ = self._download_url(poster_url, dest, "poster")
                conn.execute("UPDATE media_files SET poster_path = ?, poster_url = ? WHERE id = ?",
                             (rel, poster_url, r["id"]))
            except Exception as e:
                log.warning("poster backfill %s failed: %s", pk, e)
                break
        conn.commit()

    def _refresh_all_comments_parallel(self, source_id: str, pks: list, progress: ProgressFn,
                                       base: float, span: float,
                                       activity=None,
                                       cancel: IsCancelledFn = NO_CANCEL) -> int:
        """Sweep comments for every archived post, in parallel."""
        total = len(pks)
        total_new = 0
        lock = threading.Lock()
        done = 0

        def work(pk):
            _check_cancel(cancel)
            if activity:
                activity(f"c{pk}", f"post {pk}: comments")
            wcl = self._thread_client() if self.is_logged_in() else None
            try:
                def tick(fetched, page=None):
                    if activity:
                        msg = (f"post {pk}: {fetched} comments fetched"
                               + (f" (page {page})" if page else ""))
                        activity(f"c{pk}", msg)
                if wcl is not None:
                    return self._refresh_post_comments(source_id, pk, client=wcl,
                                                       cancel=cancel, tick=tick)
                # Guest sweep: full comment pagination from the public post
                # page (first page embedded, rest via /api/graphql).
                return self._guest_comment_sweep(source_id, pk, tick=tick,
                                                 cancel=cancel)
            except JobCancelled:
                raise
            except Exception as e:
                log.warning("comment sweep %s failed: %s", pk, e)
                return 0
            finally:
                if activity:
                    activity(f"c{pk}", None)

        with ThreadPoolExecutor(max_workers=_live_workers()) as pool:
            for n in pool.map(work, pks):
                total_new += n
                with lock:
                    done += 1
                    progress(base + span * done / max(total, 1),
                             f"Comment sweep {done}/{total} posts")
        return total_new

    # ---------------- internals ----------------

    def _save_source(self, source_id: str, user) -> None:
        conn = db.get_conn(self.data_dir, source_id)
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

    def _archive_post(self, source_id: str, m, download: bool,
                      client: Optional[Client] = None,
                      cancel: IsCancelledFn = NO_CANCEL, tick=None,
                      guest_comments: Optional[list] = None) -> dict:
        conn = db.get_conn(self.data_dir, source_id)
        post_id = f"ig:{_a(m, 'pk')}"
        new_comments = 0
        _check_cancel(cancel)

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
                files = self._download_media(source_id, post_id, m, client=client)
                db.replace_media(conn, post_id, files)
            except Exception as e:
                # media can't be downloaded (deleted/private/etc.) — keep the
                # post metadata and its source URLs, just record no local file
                log.warning("media download failed for %s: %s", post_id, e)
                db.replace_media(conn, post_id, self._urls_only(post_id, m))

        if guest_comments is not None:
            # guest mode: the public post page embeds its first comment page;
            # upsert those directly (private API rejects anonymous clients).
            new_comments = self._upsert_raw_comments(source_id, m.pk,
                                                     guest_comments)
            if tick:
                tick(len(guest_comments), 1)
        elif client is None:
            # logged out (or session expired): sweep comments through the
            # guest web path — the private-API sweep cannot run anonymously.
            new_comments = self._guest_comment_sweep(source_id, m.pk, tick=tick,
                                                     cancel=cancel)
        else:
            new_comments = self._refresh_post_comments(source_id, m.pk,
                                                       client=client,
                                                       cancel=cancel, tick=tick)
        return {"archived": True, "new_comments": new_comments}

    def _upsert_raw_comments(self, source_id: str, media_pk, comments: list) -> int:
        """Upsert a list of raw web-API comment dicts (same shape the private
        sweep parses). Returns how many were new."""
        conn = db.get_conn(self.data_dir, source_id)
        post_id = f"ig:{media_pk}"
        new_count = 0
        now = _utcnow()
        for c in comments:
            if not isinstance(c, dict) or not c.get("pk"):
                continue
            parent = None
            if c.get("parent_comment_id"):
                parent = str(c["parent_comment_id"])
            author = c.get("user") or {}
            username = author.get("username")
            name = author.get("full_name") or username
            db.upsert_comment_author(
                conn, "instagram", author.get("pk"), username, name,
                f"https://www.instagram.com/{username}/" if username else None,
                now)
            kind, murl = self._comment_media(c)
            mpath = msha = None
            if kind and murl:
                try:
                    mpath, msha = self._download_url(
                        murl,
                        os.path.join(self.media_dir, _safe_dir(source_id),
                                     str(media_pk), "comments"),
                        f"c{c['pk']}",
                    )
                except Exception as e:
                    log.warning("comment media %s failed: %s", c["pk"], e)
            first = db.upsert_comment(conn, {
                "id": f"ig:{c['pk']}",
                "post_id": post_id,
                "external_id": str(c["pk"]),
                "parent_external_id": parent,
                "author_id": f"ig:{author.get('pk')}" if author.get("pk") else None,
                "author_name": name,
                "author_username": username,
                "author_url": (f"https://www.instagram.com/{username}/"
                               if username else None),
                "text": c.get("text") or "",
                "media_kind": kind,
                "media_url": murl,
                "media_path": mpath,
                "media_sha256": msha,
                "created_at": _iso(c.get("created_at")),
                "first_archived_at": now,
                "last_refreshed": now,
            })
            if first:
                new_count += 1
        conn.commit()
        return new_count

    def _cl(self, client: Optional[Client] = None) -> Client:
        """Client to use: explicit per-thread one, else the run's active one."""
        return client or getattr(self, "_active", None) or self.client

    def _redownload_cleared(self, source_id: str, progress: ProgressFn,
                            base: float, total: float) -> int:
        """Re-fetch media for posts whose files failed integrity checks (or
        never downloaded). Returns the number of posts repaired."""
        conn = db.get_conn(self.data_dir, source_id)
        rows = conn.execute(
            """SELECT DISTINCT mf.post_id FROM media_files mf
               JOIN posts p ON p.id = mf.post_id
               WHERE p.source_id = ? AND mf.local_path IS NULL""",
            (source_id,),
        ).fetchall()
        cl = self._cl()
        fixed = 0
        rows_list = list(rows)

        def work(r):
            post_id = r["post_id"]
            pk = int(post_id.split(":", 1)[1])
            wcl = self._thread_client() if self.is_logged_in() else None
            try:
                m = None
                if wcl is not None:
                    try:
                        m = wcl.media_info(pk)
                    except Exception:
                        m = None
                if m is None:
                    # guest/web path (or session failed): public post page
                    # carries fresh URLs with no login
                    m = self._guest_post(source_id, str(pk))
                if m is None:
                    # last resort: unauthenticated embed endpoint
                    m = self._embed_as_media(source_id, pk)
                if m is None:
                    raise IgError("no source for media")
                files = self._download_media(source_id, post_id, m, client=wcl)
                db.replace_media(self._conn(source_id), post_id, files)
                return True
            except Exception as e:
                log.warning("re-download failed for %s: %s", post_id, e)
                return False

        done = 0
        with ThreadPoolExecutor(max_workers=_live_workers()) as pool:
            futures = [pool.submit(work, r) for r in rows_list]
            for fut in as_completed(futures):
                if fut.result():
                    fixed += 1
                done += 1
                progress(base + total * done / max(len(rows_list), 1),
                         f"Re-downloading media {done}/{len(rows_list)}")
        return fixed

    def _embed_as_media(self, source_id: str, pk):
        """Build a minimal media-like object from embed data (for downloads)."""
        from types import SimpleNamespace
        shortcode = self._shortcode_of(source_id, f"ig:{pk}")
        if not shortcode:
            return None
        emb = self.embed_media_info(shortcode)
        if not emb:
            return None
        return SimpleNamespace(
            pk=pk, media_type=VIDEO if emb.get("is_video") else IMAGE,
            product_type="feed", thumbnail_url=emb.get("display_url"),
            video_url=emb.get("video_url"), resources=[])

    def _raw_comment_chunks(self, media_pk, client=None,
                            max_pages: int = MAX_COMMENT_PAGES,
                            cancel: IsCancelledFn = NO_CANCEL):
        """Yield raw comment dicts from the private endpoint. We bypass
        instagrapi's Comment model because it drops the GIF/sticker 'media'
        payload we want to archive."""
        cl = self._cl(client)
        next_min = None
        last_cursor = None
        pages_done = 0
        for _ in range(max_pages):
            _check_cancel(cancel)
            try:
                params = {"min_id": next_min} if next_min else None
                result = cl.private_request(
                    f"media/{cl.media_id(str(media_pk))}/comments/", params)
            except JobCancelled:
                raise
            except Exception:
                break
            batch = result.get("comments") or []
            pages_done += 1
            yield batch, pages_done
            next_min = result.get("next_min_id")
            more = (result.get("has_more_headload_comments")
                    or result.get("has_more_comments")) and bool(next_min)
            # Guards against the server's quirks: an empty page, or a cursor
            # identical to the previous one (some posts flip has_more without
            # actually serving more comments).
            if not more or not batch or next_min == last_cursor:
                break
            last_cursor = next_min

    @staticmethod
    def _comment_media(c: dict):
        """Extract (kind, url) from a raw comment's media payload, if any.
        GIF comments carry a 'media' object with video/mp4 variants; sticker
        and image comments carry image candidates."""
        media = c.get("media")
        if not isinstance(media, dict):
            return None, None
        # GIF comments: video variants render best
        if (media.get("video_versions") or []):
            v = media["video_versions"][0] or {}
            if v.get("url"):
                return "gif", _s(v.get("url"))
        images = (media.get("image_versions2") or {}).get("candidates") or []
        if images:
            # prefer the smaller candidate (a full-res image is overkill)
            best = images[-1] if len(images) > 1 else images[0]
            if isinstance(best, dict) and best.get("url"):
                kind = "sticker" if media.get("is_sticker") else "image"
                return kind, _s(best.get("url"))
        return None, None

    def _refresh_post_comments(self, source_id: str, media_pk,
                               client=None, max_pages: int = MAX_COMMENT_PAGES,
                               cancel: IsCancelledFn = NO_CANCEL, tick=None) -> int:
        conn = db.get_conn(self.data_dir, source_id)
        post_id = f"ig:{media_pk}"
        new_count = 0
        now = _utcnow()
        fetched = 0
        pages_done = 0
        for batch, _pg in self._raw_comment_chunks(media_pk, client, max_pages,
                                                   cancel=cancel):
            for c in batch:
                if not isinstance(c, dict) or not c.get("pk"):
                    continue
                parent = None
                if c.get("replied_to_comment_id"):
                    parent = str(c["replied_to_comment_id"])
                author = c.get("user") or {}
                username = author.get("username")
                name = author.get("full_name") or username
                # track the author's CURRENT handle (updates on rename)
                db.upsert_comment_author(
                    conn, "instagram", author.get("pk"), username, name,
                    f"https://www.instagram.com/{username}/" if username else None,
                    now)
                kind, murl = self._comment_media(c)
                mpath = msha = None
                if kind and murl:
                    try:
                        mpath, msha = self._download_url(
                            murl,
                            os.path.join(self.media_dir, _safe_dir(source_id),
                                         str(media_pk), "comments"),
                            f"c{c['pk']}",
                        )
                    except Exception as e:
                        log.warning("comment media %s failed: %s", c["pk"], e)
                first = db.upsert_comment(conn, {
                    "id": f"ig:{c['pk']}",
                    "post_id": post_id,
                    "external_id": str(c["pk"]),
                    "parent_external_id": parent,
                    "author_id": f"ig:{author.get('pk')}" if author.get("pk") else None,
                    "author_name": name,
                    "author_username": username,
                    "author_url": (f"https://www.instagram.com/{username}/"
                                   if username else None),
                    "text": c.get("text") or "",
                    "media_kind": kind,
                    "media_url": murl,
                    "media_path": mpath,
                    "media_sha256": msha,
                    "created_at": _iso(c.get("created_at_utc")),
                    "first_archived_at": now,
                    "last_refreshed": now,
                })
                if first:
                    new_count += 1
            fetched += len(batch)
            if tick:
                tick(fetched, pages_done)
            conn.commit()
        return new_count

    def _conn(self, source_id: str):
        return db.get_conn(self.data_dir, source_id)

    # ---------------- downloads ----------------

    def _download_media(self, source_id: str, post_id: str, m,
                        client: Optional[Client] = None) -> list:
        """Download every file of a post into data/media/<source>/<pk>/.

        URL RESOLUTION and BYTE DOWNLOAD are separated on purpose:
        - URLs come from the cheap authenticated media_info call we already
          make for count-diffing (it carries video_url/thumbnail_url),
        - the BYTES are fetched with plain cookie-less HTTP GETs to Instagram's
          public CDN, so bulk media traffic is never tied to the account.
        Only when the media object carries no usable URLs do we fall back to
        resolving via the public embed page, and lastly to instagrapi's
        authenticated downloaders (private posts)."""
        dest = os.path.join(self.media_dir, _safe_dir(source_id), str(_a(m, "pk")))
        os.makedirs(dest, exist_ok=True)
        files = []

        cl = self._cl(client)
        media_type_raw = _a(m, "media_type")
        thumb_url = _s(_a(m, "thumbnail_url"))
        poster_url = None
        poster_src = None

        # Build (url, kind, poster_url) items WITHOUT hitting authenticated
        # download endpoints when direct URLs are available.
        items = None
        if media_type_raw == IMAGE and thumb_url:
            items = [(thumb_url, "image", None)]
        elif media_type_raw == VIDEO:
            vurl = _s(_a(m, "video_url"))
            if vurl:
                items = [(vurl, "video", thumb_url)]
        elif media_type_raw == ALBUM:
            resources = _a(m, "resources") or []
            if resources and all(_s(_a(r, "video_url")) or _s(_a(r, "thumbnail_url")) for r in resources):
                items = [(_s(_a(r, "video_url")) or _s(_a(r, "thumbnail_url")),
                          "video" if _a(r, "video_url") else "image",
                          _s(_a(r, "thumbnail_url")) if _a(r, "video_url") else None)
                         for r in resources]

        if items is None:
            # No direct URLs — resolve via the unauthenticated embed page
            shortcode = self._shortcode_of(source_id, post_id)
            emb = self.embed_media_info(shortcode) if shortcode else None
            if emb:
                if media_type_raw == ALBUM:
                    # embed only exposes the cover; per-item URLs unavailable
                    items = [(emb.get("display_url"), "image", None)]
                elif media_type_raw == VIDEO and emb.get("video_url"):
                    items = [(emb["video_url"], "video", emb.get("display_url"))]
                elif emb.get("display_url"):
                    items = [(emb["display_url"], "image", None)]

        if items is not None:
            # Unauthenticated path: plain GETs to the CDN
            paths = []
            urls = []
            kinds = []
            poster_paths = []
            poster_urls = []
            for i, (url, kind, purl) in enumerate(items):
                paths.append(self._download_url(url, dest, f"item{i + 1}")[0])
                urls.append(url)
                kinds.append(kind)
                if kind == "video" and purl:
                    try:
                        poster_paths.append(self._download_url(purl, dest, f"poster{i + 1}")[0])
                        poster_urls.append(purl)
                    except Exception:
                        poster_paths.append(None)
                        poster_urls.append(None)
                else:
                    poster_paths.append(None)
                    poster_urls.append(None)
            for i, rel in enumerate(paths):
                rel = rel.replace("\\", "/")
                full = os.path.join(self.data_dir, rel.replace("/", os.sep))
                files.append({
                    "position": i,
                    "kind": kinds[i],
                    "source_url": urls[i],
                    "local_path": rel,
                    "sha256": _sha256(full),
                    "size_bytes": os.path.getsize(full),
                    "archived_at": _utcnow(),
                    "poster_path": poster_paths[i],
                    "poster_url": poster_urls[i],
                })
            return files

        # Last resort: authenticated instagrapi downloaders
        poster_paths = []
        poster_urls = []
        if media_type_raw == IMAGE:
            paths = [cl.photo_download(_a(m, "pk"), folder=dest)]
            urls = [thumb_url]
            kinds = ["image"]
            poster_paths = [None]
            poster_urls = [None]
        elif media_type_raw == VIDEO:
            pt = (_a(m, "product_type") or "").lower()
            if pt == "igtv":
                paths = [cl.igtv_download(_a(m, "pk"), folder=dest)]
            elif pt == "clips":
                paths = [cl.clip_download(_a(m, "pk"), folder=dest)]
            else:
                paths = [cl.video_download(_a(m, "pk"), folder=dest)]
            urls = [_s(_a(m, "video_url")) or thumb_url]
            kinds = ["video"]
            poster_url = thumb_url
            poster_src = None
            if poster_url:
                try:
                    poster_src, _ = self._download_url(poster_url, dest, "poster")
                except Exception:
                    poster_src = None
            poster_paths = [poster_src]
            poster_urls = [poster_url]
        elif media_type_raw == ALBUM:
            paths = list(cl.album_download(_a(m, "pk"), folder=dest))
            resources = _a(m, "resources") or []
            urls = [_s(_a(r, "video_url")) or _s(_a(r, "thumbnail_url")) for r in resources]
            kinds = ["video" if _a(r, "video_url") else "image" for r in resources]
            if not urls:
                urls = [thumb_url] * len(paths)
                kinds = ["image"] * len(paths)
            posters = []
            purls = []
            for i, k in enumerate(kinds):
                if k == "video" and urls[i]:
                    try:
                        posters.append(self._download_url(urls[i], dest, f"poster{i + 1}")[0])
                        purls.append(urls[i])
                    except Exception:
                        posters.append(None)
                        purls.append(None)
                else:
                    posters.append(None)
                    purls.append(None)
            poster_paths = posters
            poster_urls = purls
        else:
            paths = [cl.photo_download(_a(m, "pk"), folder=dest)]
            urls = [thumb_url]
            kinds = ["image"]
            poster_paths = [None]
            poster_urls = [None]

        if media_type_raw != ALBUM:
            poster_paths = [poster_src if kinds[i] == "video" else None
                            for i in range(len(paths))]
        poster_urls = [poster_url if kinds[i] == "video" else None
                       for i in range(len(paths))]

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
                "poster_path": poster_paths[i] if i < len(poster_paths) else None,
                "poster_url": poster_urls[i] if i < len(poster_urls) else None,
            })
        return files

    def _urls_only(self, post_id: str, m) -> list:
        """Rows with source URLs but no local file (used when a download fails)."""
        files = []
        thumb_url = _s(_a(m, "thumbnail_url"))
        if _a(m, "media_type") == ALBUM:
            items = [(_s(_a(r, "video_url")) or _s(_a(r, "thumbnail_url")),
                      "video" if _a(r, "video_url") else "image",
                      _s(_a(r, "thumbnail_url")))
                     for r in (_a(m, "resources") or [])]
        else:
            items = [(_s(_a(m, "video_url")) or thumb_url,
                      "video" if _a(m, "media_type") == VIDEO else "image",
                      thumb_url if _a(m, "media_type") == VIDEO else None)]
        for i, (url, kind, poster) in enumerate(items):
            files.append({
                "position": i, "kind": kind, "source_url": url,
                "local_path": None, "sha256": None, "size_bytes": None,
                "archived_at": _utcnow(),
                "poster_path": None, "poster_url": poster,
            })
        return files

    def _download_url(self, url: str, folder: str, stem: str):
        """Download an arbitrary URL (profile pics, comment media, posters).
        Returns (relative_path, sha256) or raises."""
        os.makedirs(folder, exist_ok=True)
        ext = ".jpg"
        low = (url or "").lower()
        if ".mp4" in low:
            ext = ".mp4"
        else:
            for cand in (".png", ".webp", ".jpeg", ".jpg"):
                if cand in low:
                    ext = cand
                    break
        dest = os.path.join(folder, f"{stem}{ext}")
        url = _s(url)
        data = None
        # CDN files are public: fetch WITHOUT any account cookies first, so
        # bulk media traffic is never associated with the logged-in session.
        try:
            r = httpx.get(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                  "AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
                    "Referer": "https://www.instagram.com/",
                },
                timeout=60, follow_redirects=True)
            r.raise_for_status()
            data = r.content
        except Exception:
            pass
        if not data:
            # last resort: through the session (some legacy profile-pic URLs
            # reject cookie-less requests)
            try:
                resp = self._cl().private.get(url)
                # instagrapi's private.get may return a Response OR raw bytes
                # depending on version — handle both.
                data = resp.content if hasattr(resp, "content") else resp
            except Exception:
                pass
        if not data:
            raise IgError(f"download failed (no usable response): {url[:80]}")
        with open(dest, "wb") as f:
            f.write(data)
        rel = os.path.relpath(dest, self.data_dir).replace("\\", "/")
        return rel, _sha256(dest)