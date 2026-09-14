"""Facebook page archiver.

Two transports:

* **Guest mode** (no login, default when no token): replays the exact
  GraphQL operations an anonymous browser sends — profile feed pagination,
  the "all comments" list, and reply expansion — against /api/graphql with
  only the cookies/tokens a fresh incognito visit collects (datr + lsd).
  Works for any public page.

* **Graph API** (token for a page you administer): a user token with
  `pages_show_list` returns every managed page through /me/accounts, and we
  remember each page's own token for later use. A page access token works
  for exactly that one page. The token is stored in
  data/sessions/fb_token.json (never the password).

Same archiving contract as the Instagram side: idempotent, hashes media,
and refresh() re-pulls comments on every archived post so late comments
get picked up.
"""

import base64
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

import httpx

try:  # Chrome-TLS impersonation for the guest (unauthenticated) web paths
    from curl_cffi import requests as _creq
except ImportError:  # graceful degradation: guest mode will be unavailable
    _creq = None

from . import db
from . import integrity
from .jobs import JobCancelled, WorkerSkipped

log = logging.getLogger("igarchive")

ProgressFn = Callable[[float, str], None]
ActivityFn = Callable[[str, Optional[str]], None]
IsCancelledFn = Callable[[], bool]
NOOP: ProgressFn = lambda pct, msg: None
NO_CANCEL: IsCancelledFn = lambda: False


def _check_cancel(cancel: Optional[IsCancelledFn]) -> None:
    """Raises JobCancelled when the whole run is cancelled."""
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


# =====================================================================
# Guest mode: logged-out Facebook via the website's own GraphQL endpoint
#
# Unlike Instagram (whose list endpoint honors 750-post pages), Facebook
# hard-caps every page we need: the profile feed serves 3 stories per
# request and the comment list 10 comments per request, no matter what we
# ask for. Archiving therefore costs many thousands of small requests, which
# is what makes it rate-limit sensitive. Guest pacing is entirely separate
# from the Instagram pacers in ig.py — IG's aggressive floors must not leak
# over, and Facebook's budget is measured in requests per second from this
# IP, not per operation.
# =====================================================================

# --- one limiter for ALL Facebook traffic -------------------------------
#
# Facebook's logged-out limiter reacts to the AGGREGATE request rate from an
# IP (and secondarily the anonymous datr session it issued), not to each
# operation separately. The earlier design had two independent pacers, so six
# comment workers fired ~4 requests/second while the feed walked at 1.5s —
# the endpoint saw ~5 req/s and answered code 1675004 "Rate limit exceeded".
#
# So the total rate is now the controlled quantity: every facebook.com
# request in every worker passes through FB_THROTTLE, which tunes itself with
# AIMD — it starts conservative, probes a little faster after a long clean
# streak, and multiplies its delay on pushback. That converges on the fastest
# rate this IP is actually allowed instead of guessing a constant, and it
# degrades safely (slower, never a retry storm) on a hot IP.
FB_GUEST_REQUEST_DELAY = 0.6   # start here: ~1.6 requests/second, all-in
FB_GUEST_MIN_DELAY = 0.25      # fastest the probe will ever go (~4 req/s)
FB_GUEST_MAX_DELAY = 5.0       # slowest the backoff will go (0.2 req/s)
FB_GUEST_PROBE_AFTER = 150     # clean requests before probing a faster rate
FB_GUEST_PROBE_SECONDS = 60.0  # ...or this long clean, whichever comes first
FB_GUEST_PROBE_MIN = 10        # never probe on fewer clean requests than this
FB_GUEST_PROBE_STEP = 0.90     # multiplicative speed-up per probe
# Halving the rate (doubling the interval) on pushback is the classic AIMD
# decrease: one trip from the 0.6s base takes us to 1.2s, two to 2.4s. A
# gentler factor tempted us to keep running just under the limiter, which is
# how the IP got hot in the first place.
FB_GUEST_DECREASE = 2.0

# Parallel guest archive workers: with one global limiter, extra workers no
# longer mean extra requests/second — they just overlap media downloads,
# parsing and DB writes with the waiting. 6 is plenty.
FB_GUEST_WORKERS = 6

# Safety caps: one mega-post can't pin a worker forever.
FB_GUEST_MAX_COMMENT_PAGES = 2000   # 10/page → 20k comments
FB_GUEST_MAX_FEED_PAGES = 3000      # 3/page → 9k posts

# How many times a media repair will retry one post before giving up on it.
# A post whose story genuinely carries no fetchable media would otherwise be
# re-requested on every repair run, forever.
FB_MEDIA_REPAIR_ATTEMPTS = 3


class _FbThrottle:
    """One rate limiter shared by every Facebook request.

    `wait()` serialises all callers and spaces them by the current interval;
    `success()` counts a clean streak and probes slightly faster once the
    streak is long enough; `penalty()` multiplies the interval (the
    multiplicative decrease of AIMD) so pushback costs throughput immediately
    rather than costing a burst of retries.

    The tuned interval is persisted next to the cooldown so that restarting
    the server — which is exactly what happens right before a worried user
    re-runs a job — does not reset us to an aggressive rate against an IP that
    Facebook is already throttling."""

    def __init__(self, delay: float, fast: float, slow: float):
        self._lock = threading.Lock()
        self._fast = float(fast)
        self._slow = float(slow)
        self._delay = max(self._fast, min(self._slow, float(delay)))
        self._last = 0.0
        self._clean = 0
        self._penalties = 0
        self._last_probe = time.monotonic()
        self._state_path: Optional[str] = None
        self._loaded = False

    # ---- configuration ----

    def set_bounds(self, fast: Optional[float] = None,
                   slow: Optional[float] = None) -> None:
        """Move the probe floor / backoff ceiling (used by fb_set_tuning)."""
        with self._lock:
            if fast is not None:
                self._fast = max(0.0, float(fast))
            if slow is not None:
                self._slow = max(0.1, float(slow))
            self._delay = max(self._fast, min(self._slow, self._delay))

    def set_delay(self, delay: float) -> None:
        with self._lock:
            self._delay = max(self._fast, min(self._slow, float(delay)))
            self._clean = 0
            self._persist_locked()

    # ---- persistence ----

    def bind_state(self, path: str) -> None:
        """Point the throttle at data/fb_state.json and load what a previous
        process learned (tuned delay + the cooldown deadline)."""
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            self._state_path = path
            try:
                with open(path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
            except FileNotFoundError:
                return
            except Exception as e:
                log.warning("fb throttle state unreadable: %s", e)
                return
            d = saved.get("request_delay")
            if isinstance(d, (int, float)):
                self._delay = max(self._fast, min(self._slow, float(d)))
            try:
                self._clean = int(saved.get("clean_streak") or 0)
                self._penalties = int(saved.get("penalties") or 0)
            except (TypeError, ValueError):
                pass
            until = saved.get("cooldown_until")
            if isinstance(until, (int, float)):
                FB_COOLDOWN.restore(float(until))
            if self._delay > FB_GUEST_REQUEST_DELAY:
                log.info("fb throttle restored: 1 request / %.2fs (base %.2fs)",
                         self._delay, FB_GUEST_REQUEST_DELAY)

    def _persist_locked(self) -> None:
        """Write the tuned delay + cooldown deadline. Called with the lock
        held; takes the gate's lock inside, never the other way round."""
        path = self._state_path
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"request_delay": round(self._delay, 3),
                           "clean_streak": self._clean,
                           "penalties": self._penalties,
                           "cooldown_until": FB_COOLDOWN.until_wall()}, f)
            os.replace(tmp, path)
        except Exception as e:
            log.debug("fb throttle state unwritable: %s", e)

    # ---- pacing ----

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            sleep = self._delay - (now - self._last)
            self._last = now + max(0.0, sleep)
        if sleep > 0:
            time.sleep(sleep)

    def success(self) -> None:
        """One clean response: count it, and every so often try going a
        little faster (the additive-increase half, done multiplicatively
        because the quantity is an interval).

        Probing on either a count OR elapsed clean seconds matters: from a
        deep backoff (5s apart) a pure count would mean ~12 minutes between
        probes, so a bad morning would leave the archive crawling all
        afternoon. Time-based probing bounds the recovery at ~20 minutes."""
        with self._lock:
            self._clean += 1
            now = time.monotonic()
            due = (self._clean >= FB_GUEST_PROBE_AFTER
                   or (self._clean >= FB_GUEST_PROBE_MIN
                       and now - self._last_probe >= FB_GUEST_PROBE_SECONDS))
            if not due or self._delay <= self._fast:
                return
            self._clean = 0
            self._last_probe = now
            self._delay = max(self._fast, self._delay * FB_GUEST_PROBE_STEP)
            delay = self._delay
            self._persist_locked()
        log.info("fb throttle probe: 1 request / %.2fs", delay)

    def penalty(self) -> None:
        """Facebook pushed back: slow down now and stay slower until a long
        clean streak earns the speed back."""
        with self._lock:
            self._penalties += 1
            self._clean = 0
            self._last_probe = time.monotonic()
            self._delay = min(self._slow, self._delay * FB_GUEST_DECREASE)
            delay = self._delay
            n = self._penalties
            self._persist_locked()
        log.warning("fb throttle slowed to 1 request / %.2fs after %d "
                    "pushback(s)", delay, n)

    def delay(self) -> float:
        with self._lock:
            return self._delay

    def state(self) -> dict:
        with self._lock:
            return {"delay": round(self._delay, 2), "base": FB_GUEST_REQUEST_DELAY,
                    "min": self._fast, "max": self._slow,
                    "penalties": self._penalties,
                    "clean_streak": self._clean}


FB_THROTTLE = _FbThrottle(FB_GUEST_REQUEST_DELAY, FB_GUEST_MIN_DELAY,
                          FB_GUEST_MAX_DELAY)


class _CooldownGate:
    """Process-wide pause switch for Facebook's rate limiter.

    When any response carries an explicit rate-limit error (code 1675004
    "Rate limit exceeded"), every FB request in every worker sleeps until
    the gate expires — retrying into a tripped limiter only extends the flag.
    Short initial cooldown, escalating if Facebook re-trips right after
    expiry, and (unlike before) the ladder is forgiven again after a long run
    of clean responses and the deadline is persisted to disk, so restarting
    the server does not hand us a fresh budget against a flagged IP."""

    BASE_SECONDS = 90.0
    MAX_SECONDS = 900.0
    CLEAN_TO_FORGIVE = 20  # clean responses before the ladder resets

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until = 0.0        # wall clock, so it can be persisted
        self._escalation = 0
        self._trips = 0
        self._clean = 0

    def trigger(self, source: str = "") -> float:
        """Record a rate-limit response and extend the cooldown. Returns the
        cooldown length applied (the caller also slows the throttle).

        A rate-limit response that lands while the gate is *already* armed
        belongs to the episode that armed it: with several workers in flight,
        one real trip produces a handful of late responses, and escalating for
        each of them walked the ladder to the 15-minute ceiling within seconds
        — which then looked exactly like "ratelimiting is broken". Only a trip
        arriving at an *unarmed* gate is a new episode and earns a longer
        rung; the duplicates just extend the current pause by their own
        length, never past it."""
        with self._lock:
            self._trips += 1
            self._clean = 0
            now = time.time()
            if self._until > now:
                # same episode — hold this rung, do not climb it
                secs = self._until - now
                same_episode = True
            else:
                self._escalation = min(self._escalation + 1, 10)
                secs = min(self.BASE_SECONDS * (2 ** (self._escalation - 1)),
                           self.MAX_SECONDS)
                self._until = now + secs
                same_episode = False
            trips, level = self._trips, self._escalation
        if same_episode:
            log.info("fb rate limit hit (%s) — same episode, holding the "
                     "%.0fs cooldown (trip #%d, level %d)",
                     source, secs, trips, level)
        else:
            log.warning("fb rate limit hit (%s) — cooling down %.0fs "
                        "(trip #%d, level %d)", source, secs, trips, level)
        return secs

    def trips(self) -> int:
        """Total trips this process has seen — lets a caller tell "my request
        just tripped the limiter" from "it failed for another reason" and
        decline to retry into the flag."""
        with self._lock:
            return self._trips

    def until_wall(self) -> float:
        with self._lock:
            return self._until

    def restore(self, until_wall: float) -> None:
        """Re-arm a cooldown recorded by a previous process."""
        with self._lock:
            if until_wall and until_wall > time.time():
                self._until = max(self._until, until_wall)
                self._escalation = max(self._escalation, 1)
                log.info("fb cooldown restored from disk: %.0fs remaining",
                         self._until - time.time())

    def wait_if_active(self, cancel: Optional[IsCancelledFn] = None) -> bool:
        """Block while the gate is armed. Returns True when it actually had to
        wait, so a caller can re-stagger behind the other waiters instead of
        letting the whole herd leave the instant the gate lifts."""
        announced = False
        waited = False
        while True:
            with self._lock:
                remaining = self._until - time.time()
            if remaining <= 0:
                return waited
            waited = True
            if not announced:
                log.info("fb cooldown active — holding the next request %.0fs",
                         remaining)
                announced = True
            if cancel is not None and cancel():
                return waited
            time.sleep(min(remaining, 2.0))

    def settle(self) -> None:
        """Called on every clean response. Once a long enough clean streak has
        accumulated after the cooldown expired, forgive the escalation so the
        next trip starts at 90s again instead of at the 15-minute ceiling."""
        with self._lock:
            if self._clean < self.CLEAN_TO_FORGIVE:
                self._clean += 1
                return
            if self._until and time.time() > self._until and self._escalation:
                log.info("fb limiter settled — resetting the cooldown ladder")
                self._escalation = 0
                self._clean = 0

    def state(self) -> dict:
        with self._lock:
            remaining = max(0.0, self._until - time.time())
            return {"active": remaining > 0, "seconds_left": round(remaining),
                    "trips": self._trips}


FB_COOLDOWN = _CooldownGate()


def _rate_limit_codes(errs) -> list:
    """Errors that mean Facebook is throttling us, not that the request was
    malformed. 1675004 is the explicit "Rate limit exceeded"; 1675011 is the
    field_exception the feed returns when the logged-out cursor budget is
    spent (the walk dies early and every window then dies early too)."""
    out = []
    if not isinstance(errs, list):
        return out
    for e in errs:
        if not isinstance(e, dict):
            continue
        msg = str(e.get("message", "")).lower()
        if e.get("code") in (1675004, 1675011) \
                or "rate limit" in msg or "too many requests" in msg:
            out.append(e)
    return out


def _looks_rate_limited(errs) -> bool:
    """Hard throttle: the gate must hold because Facebook rejected us.
    Only the explicit 1675004 (or its message) counts — the softer cursor
    field_exception slows the throttle down without freezing the whole app."""
    for e in _rate_limit_codes(errs):
        msg = str(e.get("message", "")).lower()
        if e.get("code") == 1675004 or "rate limit" in msg \
                or "too many requests" in msg:
            return True
    return False


def _on_rate_limited(source: str) -> None:
    """One place where a throttling response is acted on: hold every worker
    behind the gate, and permanently slow the shared rate. Deliberately does
    not nest the two locks (the gate's trigger releases before the throttle
    takes its own)."""
    FB_COOLDOWN.trigger(source)
    FB_THROTTLE.penalty()


def fb_get_tuning() -> dict:
    return {
        "request_delay": round(FB_THROTTLE.delay(), 3),
        "base_delay": FB_GUEST_REQUEST_DELAY,
        "backoff_delay": FB_GUEST_MAX_DELAY,
        "workers": FB_GUEST_WORKERS,
    }


def fb_set_tuning(**vals) -> dict:
    global FB_GUEST_REQUEST_DELAY, FB_GUEST_MAX_DELAY, FB_GUEST_WORKERS
    if vals.get("request_delay") is not None:
        FB_GUEST_REQUEST_DELAY = max(0.0, min(30.0, float(vals["request_delay"])))
        FB_THROTTLE.set_delay(FB_GUEST_REQUEST_DELAY)
    if vals.get("backoff_delay") is not None:
        FB_GUEST_MAX_DELAY = max(1.0, min(120.0, float(vals["backoff_delay"])))
        FB_THROTTLE.set_bounds(slow=FB_GUEST_MAX_DELAY)
    if vals.get("workers") is not None:
        FB_GUEST_WORKERS = max(1, min(16, int(vals["workers"])))
    return fb_get_tuning()


_FB_TLS = threading.local()


def _thread_guest() -> "FbGuest":
    """One FbGuest per worker thread — the session carries cookie state that
    must not be mutated by concurrent workers (same rule as ig.WebGuest)."""
    g = getattr(_FB_TLS, "guest", None)
    if g is None:
        g = FbGuest()
        _FB_TLS.guest = g
    return g


class FbGuest:
    """Unauthenticated Facebook access via www.facebook.com, impersonating a
    Chrome TLS fingerprint (curl_cffi). One GET of a page's HTML collects the
    anonymous cookies (datr, sb) plus the LSD token and client revision the
    GraphQL form requires; everything after that replays the exact Relay
    operations the logged-out browser sends:

      feed page      ProfileCometTimelineFeedRefetchQuery   (3 stories/page)
      comments p0    CommentListComponentsRootQuery         (10 comments/page)
      comments N     CommentsListComponentsPaginationQuery
      replies        Depth1CommentsListPaginationQuery      (per-comment token)

    Validated against facebook.com/pslatlanta and a 420-comment reel on
    2026-09-12; doc_ids are Facebook-published persisted queries (they change
    when Facebook ships, so a sudden all-queries-fail means re-capture)."""

    GRAPHQL_URL = "https://www.facebook.com/api/graphql"

    DOC_FEED = "29183747561227112"        # ProfileCometTimelineFeedRefetchQuery
    DOC_COMMENTS = "28606658605652949"    # CommentListComponentsRootQuery
    DOC_COMMENTS_PAGE = "38793230253624502"  # CommentsListComponentsPaginationQuery
    DOC_REPLIES = "27885623341116045"     # Depth1CommentsListPaginationQuery

    # Relay provider booleans the feed op declares; static copy of what the
    # logged-out browser sends. The endpoint rejects the query without them.
    FEED_PV = {
        "__relay_internal__pv__GHLShouldChangeAdIdFieldNamerelayprovider": False,
        "__relay_internal__pv__GHLShouldChangeSponsoredDataFieldNamerelayprovider": False,
        "__relay_internal__pv__CometFeedStory_enable_reactor_facepilerelayprovider": False,
        "__relay_internal__pv__CometFeedStory_enable_social_bubblesrelayprovider": False,
        "__relay_internal__pv__CometFeedStory_enable_post_permalink_white_space_clickrelayprovider": False,
        "__relay_internal__pv__CometUFICommentActionLinksRewriteEnabledrelayprovider": False,
        "__relay_internal__pv__CometUFICommentAvatarStickerAnimatedImagerelayprovider": False,
        "__relay_internal__pv__IsWorkUserrelayprovider": False,
        "__relay_internal__pv__TestPilotShouldIncludeDemoAdUseCaserelayprovider": False,
        "__relay_internal__pv__FBReels_deprecate_short_form_video_context_gkrelayprovider": False,
        "__relay_internal__pv__FBReels_enable_view_dubbed_audio_type_gkrelayprovider": False,
        "__relay_internal__pv__CometFeedShareMedia_shouldPrefetchShareImagerelayprovider": False,
        "__relay_internal__pv__CometImmersivePhotoCanUserDisable3DMotionrelayprovider": False,
        "__relay_internal__pv__WorkCometIsEmployeeGKProviderrelayprovider": False,
        "__relay_internal__pv__IsMergQAPollsrelayprovider": False,
        "__relay_internal__pv__FBReelsMediaFooter_comet_enable_reels_ads_gkrelayprovider": True,
        "__relay_internal__pv__CometUFIReactionsEnableShortNamerelayprovider": False,
        "__relay_internal__pv__CometUFICommentAutoTranslationTyperelayprovider": "AUTO_TRANSLATE",
        "__relay_internal__pv__CometUFIShareActionMigrationrelayprovider": True,
        "__relay_internal__pv__CometUFISingleLineUFIrelayprovider": False,
        "__relay_internal__pv__relay_provider_comet_ufi_ssr_seo_deferrelayprovider": True,
        "__relay_internal__pv__CometUFI_dedicated_comment_routable_dialog_gkrelayprovider": True,
        "__relay_internal__pv__ReelsIFUCard_reelsIFULikeCountrelayprovider": False,
        "__relay_internal__pv__FBReelsIFUTileContent_reelsIFUPlayOnHoverrelayprovider": False,
        "__relay_internal__pv__GroupsCometGYSJFeedItemHeightrelayprovider": 150,
        "__relay_internal__pv__StoriesShouldEnablePhotosensitiveContentWarningrelayprovider": False,
        "__relay_internal__pv__ShouldEnableBakedInTextStoriesrelayprovider": False,
        "__relay_internal__pv__StoriesShouldIncludeFbNotesrelayprovider": False,
    }
    COMMENT_PV = {
        "__relay_internal__pv__CometUFICommentAutoTranslationTyperelayprovider": "AUTO_TRANSLATE",
        "__relay_internal__pv__CometUFICommentAvatarStickerAnimatedImagerelayprovider": False,
        "__relay_internal__pv__CometUFICommentActionLinksRewriteEnabledrelayprovider": False,
        "__relay_internal__pv__IsWorkUserrelayprovider": False,
    }

    INTENT_ALL_COMMENTS = "RANKED_UNFILTERED_CHRONOLOGICAL_REPLIES_INTENT_V1"

    def __init__(self):
        if _creq is None:
            raise FbError("curl_cffi is not installed — Facebook guest mode unavailable")
        self._s = _creq.Session(impersonate="chrome")
        self._warmed_page: Optional[str] = None

    def reset_session(self) -> None:
        """Drop the session and its cookies: the next _warm() GET mints a new
        anonymous datr. Only ever called on the session that actually tripped
        the limiter, so a flagged cookie is never reused — deliberately NOT
        broadcast to the other workers, since re-minting a session per worker
        on every trip is a burst of fresh requests at exactly the moment
        Facebook is throttling us."""
        try:
            self._s.close()
        except Exception:
            pass
        self._s = _creq.Session(impersonate="chrome")
        self._warmed_page = None

    # ---------------- session bootstrap ----------------

    def _warm(self, page_url: str) -> None:
        """GET the page HTML once: collects datr/sb cookies, the LSD token and
        the client revision — everything the GraphQL form needs. Re-warms on
        a different page (lsd is per-page-load)."""
        if self._warmed_page == page_url:
            return
        FB_THROTTLE.wait()
        r = self._s.get(page_url, headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none", "Upgrade-Insecure-Requests": "1",
        }, timeout=45)
        if r.status_code != 200 or '"LSD",[]' not in r.text:
            if r.status_code != 200:
                # a refused page load is real pushback, not a layout change
                FB_THROTTLE.penalty()
            raise FbError(f"Facebook returned HTTP {r.status_code} for {page_url} "
                          "— page may not exist or is not public")
        FB_THROTTLE.success()
        lsd = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', r.text)
        rev = re.search(r'"client_revision":(\d+)', r.text)
        if not lsd or not rev:
            raise FbError("Could not read Facebook's session tokens from the "
                          "page — the site layout may have changed")
        self._lsd = lsd.group(1)
        self._rev = rev.group(1)
        self._warmed_page = page_url

    @staticmethod
    def parse_stream(body: str) -> list:
        """Relay streams one JSON object per \r\n line; merge-parse them."""
        chunks = []
        for line in body.split("\r\n"):
            line = line.strip()
            if line:
                try:
                    chunks.append(json.loads(line))
                except Exception:
                    pass
        return chunks

    def _graphql(self, name: str, doc_id: str, variables: dict,
                 referer: str,
                 cancel: Optional[IsCancelledFn] = None) -> Optional[str]:
        """POST one Relay operation. Returns the raw body or None on failure.

        Every call — feed, comment list, reply expansion — goes through the
        one process-wide throttle and the cooldown gate, so the aggregate
        request rate from this machine stays inside what Facebook's
        logged-out limiter allows however many workers are running. That is
        the whole point: the limiter counts requests per IP, so pacing each
        operation class separately let the comment workers overshoot it.
        """
        _check_cancel(cancel)
        if self._warmed_page != referer:
            self._warm(referer)
        # Cooldown first (cheap: bail before claiming a pacing slot), then the
        # shared rate limit. Then re-check the gate *after* pacing, which is
        # the one that matters: pacing can sleep for seconds, and a sibling
        # worker may have tripped the limiter during that sleep. Without this
        # second check every in-flight worker fired anyway, and each response
        # tripped the limiter again.
        FB_COOLDOWN.wait_if_active(cancel)
        FB_THROTTLE.wait()
        if FB_COOLDOWN.wait_if_active(cancel):
            # Parking releases every waiter at the same instant; claim a fresh
            # pacing slot so they leave one-at-a-time instead of in a burst
            # that re-trips the limiter the moment it lifts.
            FB_THROTTLE.wait()
        # A cancel arriving while parked must not still fire the request: the
        # gate wait checks the cancel flag so a stopped job unwinds promptly,
        # and without this re-check every parked worker sent one more request
        # on its way out.
        _check_cancel(cancel)
        form = {
            "av": "0", "__aaid": "0", "__user": "0", "__a": "1",
            "__req": "g", "__hs": "20708.HYP:comet_loggedout_pkg.2.1...0",
            "dpr": "1", "__ccg": "EXCELLENT", "__rev": self._rev,
            "__s": "x", "__hsi": "0", "__comet_req": "15", "lsd": self._lsd,
            "jazoest": "22542", "__spin_r": self._rev, "__spin_b": "trunk",
            "__spin_t": str(int(time.time())),
            "__crn": "comet.fbweb.CometProfilePlusLoggedOutRoute",
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": name,
            "server_timestamps": "true",
            "variables": json.dumps(variables, separators=(",", ":")),
            "doc_id": doc_id,
        }
        try:
            r = self._s.post(self.GRAPHQL_URL, headers={
                "content-type": "application/x-www-form-urlencoded",
                "origin": "https://www.facebook.com",
                "referer": referer,
                "x-fb-friendly-name": name,
                "x-fb-lsd": self._lsd,
                "x-csrftoken": self._lsd,
            }, data=form, timeout=60)
        except Exception as e:
            # transport trouble, not pushback: don't permanently slow the
            # shared rate for a flaky socket, just don't spin
            log.warning("fb guest %s failed: %s", name, e)
            time.sleep(1.0)
            return None
        if r.status_code == 429:
            _on_rate_limited(f"{name} HTTP 429")
            self.reset_session()
            return None
        if r.status_code != 200:
            log.warning("fb guest %s -> HTTP %s", name, r.status_code)
            time.sleep(1.0)
            return None
        chunks = self.parse_stream(r.text)
        if not chunks:
            log.warning("fb guest %s -> unparseable body (%d B)", name, len(r.text))
            time.sleep(1.0)
            return None
        # Inspect errors on EVERY response, not just the empty ones: the feed
        # reports throttling as a per-field exception (1675011) that still
        # ships partial data, which is why the old code never noticed it and
        # kept walking into a shrinking cursor budget.
        errs = [e for c in chunks for e in (c.get("errors") or [])
                if isinstance(e, dict)]
        data_chunks = [c for c in chunks if c.get("data")]
        pushed_back = False
        if _looks_rate_limited(errs):
            log.warning("fb guest %s -> rate limited: %s", name,
                        json.dumps(errs)[:200])
            _on_rate_limited(name)
            self.reset_session()  # the session that tripped requests no more
            pushed_back = True
            if not data_chunks:
                return None
        elif _rate_limit_codes(errs):
            # softer signal (cursor budget spent): slow the shared rate, keep
            # the partial data, let the windowed walk chain the next window
            log.info("fb guest %s -> throttle signal: %s", name,
                     json.dumps(errs)[:160])
            FB_THROTTLE.penalty()
            pushed_back = True
        if not data_chunks:
            log.warning("fb guest %s -> graphql error: %s", name,
                        json.dumps(errs)[:200] if errs else "no data")
            return None
        if not pushed_back:
            # only a genuinely clean response earns speed back / forgives the
            # cooldown ladder
            FB_THROTTLE.success()
            FB_COOLDOWN.settle()
        return r.text

    def _graphql_retry(self, name: str, doc_id: str, variables: dict,
                       referer: str,
                       cancel: Optional[IsCancelledFn] = None,
                       attempts: int = 3) -> Optional[str]:
        """_graphql with bounded retries. A transient failure must not look
        like end-of-data to the walkers (which would silently truncate a
        walk). A rate-limit response is the one thing we never retry: the gate
        already paused everyone, and re-issuing the request is precisely what
        deepens the flag — the caller treats None as end-of-data and either
        chains the next time window or leaves the post for a later run."""
        for _i in range(max(1, attempts)):
            trips_before = FB_COOLDOWN.trips()
            body = self._graphql(name, doc_id, variables, referer, cancel)
            if body is not None:
                return body
            if cancel is not None and cancel():
                return None
            if FB_COOLDOWN.trips() != trips_before:
                log.warning("fb guest %s: rate limited — not retrying", name)
                return None
        log.warning("fb guest %s: giving up after %d attempts (page walk "
                    "will stop short of the true end)", name, attempts)
        return None

    # ---------------- profile / feed ----------------

    @staticmethod
    def normalize_page(identifier: str) -> str:
        """Accept a full page URL, vanity path, or numeric id and return the
        canonical https://www.facebook.com/<vanity>/ URL."""
        ident = (identifier or "").strip()
        m = re.match(r"^(?:https?://)?(?:www\.|m\.|web\.)?facebook\.com/?([^/?#]*)", ident)
        if m and m.group(1):
            slug = m.group(1)
        else:
            slug = ident.lstrip("/")
        # paths that are NOT vanity names
        if slug in ("", "profile.php"):
            # numeric id may arrive as ?id=123 on profile.php links
            m2 = re.search(r"[?&]id=(\d{5,})", ident)
            if m2:
                slug = m2.group(1)
            else:
                raise FbError("Could not read a page name or id from "
                              f"{identifier!r} — expected e.g. "
                              "facebook.com/<pagename> or a numeric page id")
        # people/profile/reel paths under a vanity are still page links
        slug = slug.rstrip("/")
        return f"https://www.facebook.com/{slug}/"

    def page_info(self, page_url: str) -> dict:
        """Page identity from its HTML (name, numeric id, profile pic, counts)
        plus the first feed cursor discovered (the page preloads stories)."""
        self._warm(page_url)
        # re-fetch: _warm() keeps the body but doesn't return it
        FB_THROTTLE.wait()
        r = self._s.get(page_url, headers={
            "Accept-Language": "en-US,en;q=0.9", "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin",
            "Upgrade-Insecure-Requests": "1",
        }, timeout=45)
        FB_THROTTLE.success()
        html = r.text
        out = {"page_url": page_url}
        m = re.search(r'<meta property="og:title" content="([^"]+)"', html) \
            or re.search(r'"name":"([^"]{1,120})","short_name"', html)
        if m:
            out["name"] = m.group(1)
        m = re.search(r'"userID":"(\d{6,})"', html) \
            or re.search(r'"pageID":"(\d{6,})"', html)
        if m:
            out["page_id"] = m.group(1)
        else:
            # fall back to the first legacy story id's owner segment
            m = re.search(r'"id":"Uzpf(\d{6,})', html)
            if m:
                out["page_id"] = m.group(1)
        if not out.get("page_id"):
            raise FbError(f"Could not find the numeric page id on {page_url} "
                          "— is this a public page?")
        m = re.search(r'<meta property="og:image" content="([^"]+)"', html)
        if m:
            out["profile_pic_url"] = m.group(1).replace("&amp;", "&")
        m = re.search(r'"follower_count":"?(\d+)"?', html) \
            or re.search(r'"fan_count":(\d+)', html)
        if m:
            out["follower_count"] = int(m.group(1))
        return out

    def fetch_post_preview(self, permalink: str) -> dict:
        """Recover what the logged-out feed omits for link/event/share posts,
        from the post's own public permalink page (one request, no login):
        og:title / og:description (the real caption text), og:image (cover or
        video poster), and the canonical og:url.

        Validated on pslatlanta (2026-09-13): event permalinks give the event
        title + date description + lookaside cover; link shares give the
        attachment preview image via external-*.fbcdn; ordinary posts give
        the caption as og:description.
        Returns {} on any failure — callers must treat it as best-effort.
        """
        out = {}
        if not permalink or not permalink.startswith("http"):
            return out
        try:
            FB_THROTTLE.wait()
            r = self._s.get(permalink, headers={
                "Accept-Language": "en-US,en;q=0.9",
                "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "same-origin",
                "Upgrade-Insecure-Requests": "1",
            }, timeout=45)
            FB_THROTTLE.success()
            if r.status_code != 200:
                return out
            h = r.text

            def og(prop):
                m = re.search(r'<meta property="%s" content="([^"]*)"' % prop, h)
                if not m:
                    return None
                # meta content is HTML-escaped (&#x203c; etc.)
                v = html.unescape(m.group(1)).strip()
                return v or None

            title = og("og:title")
            desc = og("og:description")
            image = og("og:image")
            if image:
                image = image.replace("&amp;", "&")
            # og:title is the PAGE name on ordinary posts — that is not the
            # post's text and must not be stored as the caption. On event
            # permalinks it is the event title, which is.
            is_event = "/events/" in permalink or "lookaside.fbsbx.com" in (image or "")
            out["title"] = title if (is_event and title) else None
            out["description"] = desc
            out["image_url"] = image
            out["is_event"] = is_event
            return out
        except Exception as e:
            log.warning("fb preview %s failed: %s", permalink, e)
            return {}

    @staticmethod
    def stories_of(body: str) -> list:
        """Every Story node in a feed response (walks the streamed chunks)."""
        stories = []
        seen = set()
        for c in FbGuest.parse_stream(body):
            stack = [c.get("data") or {}]
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    if cur.get("__typename") == "Story" and cur.get("id") and cur["id"] not in seen:
                        seen.add(cur["id"])
                        stories.append(cur)
                    stack.extend(cur.values())
                elif isinstance(cur, list):
                    stack.extend(cur)
        return stories

    @staticmethod
    def decode_story_id(sid: str) -> Optional[str]:
        """base64 legacy story id 'Uzpf…' -> post id (middle segment)."""
        try:
            raw = base64.b64decode(sid + "===").decode(errors="replace")
        except Exception:
            return None
        parts = raw.split(":")
        # page:post:post  (or page:VK:video for reels)
        return parts[1] if len(parts) >= 2 else None

    def feed_pages(self, page_url: str, page_id: str, cursor: Optional[str] = None,
                   max_pages: int = FB_GUEST_MAX_FEED_PAGES, cancel=None,
                   before: Optional[int] = None):
        """Yield (stories, next_cursor) pages from the profile feed.

        `before` (unix ts) opens the walk at posts older than that time —
        used by feed_walk to chain time windows once a cursor dies."""
        referer = page_url
        for _ in range(max_pages):
            v = {
                "afterTime": None, "beforeTime": before, "count": 3,
                "cursor": cursor, "feedLocation": "TIMELINE",
                "feedbackSource": 0, "focusCommentID": None,
                "memorializedSplitTimeFilter": None, "omitPinnedPost": True,
                "postedBy": None, "privacy": None,
                "privacySelectorRenderLocation": "COMET_STREAM",
                "referringStoryRenderLocation": None, "renderLocation": "timeline",
                "scale": 1, "stream_count": 1, "taggedInOnly": None,
                "trackingCode": None, "useDefaultActor": False,
                "id": page_id,
            }
            v.update(self.FEED_PV)
            body = self._graphql_retry("ProfileCometTimelineFeedRefetchQuery",
                                       self.DOC_FEED, v, referer, cancel)
            if not body:
                return
            stories = self.stories_of(body)
            m = re.search(r'"end_cursor":"([^"]+)"', body)
            nxt = m.group(1) if m else None
            yield stories, nxt
            if not stories or not nxt:
                return
            cursor = nxt

    # Facebook cuts a logged-out cursor walk short after a few dozen pages
    # (rate limiter; observed ceilings 24–111 posts, shrinking with use).
    # But the op's beforeTime variable opens a FRESH cursor at any point in
    # the page's history, so instead of one long walk we chain time windows:
    # walk until the cursor dies, then restart from just before the oldest
    # post seen. Each window is short; together they reach any depth
    # (validated 2026-09-12: 3 chained windows, 1 duplicate post).
    WINDOW_PAGES = 8   # pages per time window (8 x 3 = 24 posts)
    MAX_WINDOWS = 700  # hard backstop ≈ 2100 posts per run

    @staticmethod
    def _throttled(pushed_back: int, progress: str) -> "FbError":
        """The honest message for work Facebook throttled into uselessness.
        A user-facing FbError beats either a silent truncation (the old
        behaviour: a 1,555-post page reported as 39 posts) or grinding through
        hours of escalating cooldowns for a handful of requests."""
        return FbError(
            "Facebook is rate-limiting this IP right now — "
            f"{progress} (pushed back {pushed_back} time(s)). Nothing further "
            "will be fetched; wait for the limit to cool off (usually a few "
            "hours) and run it again. Everything already archived is safe.")

    def feed_walk(self, page_url: str, page_id: str, cancel=None,
                  max_posts: int = 0):
        """Yield story nodes across chained beforeTime windows, deduped.

        Each window walks a few pages from a fresh cursor; when it dies
        (cursor cut by the limiter, or natural end), the next window restarts
        strictly before the oldest post the whole walk has seen so far."""
        trips_at_start = FB_COOLDOWN.trips()
        seen = set()
        emitted = 0
        oldest_seen: Optional[int] = None
        for _w in range(self.MAX_WINDOWS):
            window_new = 0
            window_oldest: Optional[int] = None
            for stories, nxt in self.feed_pages(page_url, page_id,
                                                before=(oldest_seen - 1
                                                        if oldest_seen else None),
                                                max_pages=self.WINDOW_PAGES,
                                                cancel=cancel):
                for st in stories:
                    ts = st.get("creation_time")
                    if ts:
                        ts = int(ts)
                        if window_oldest is None or ts < window_oldest:
                            window_oldest = ts
                    pid = st.get("post_id") or FbGuest.decode_story_id(
                        st.get("id") or "")
                    if not pid or pid in seen:
                        continue
                    seen.add(pid)
                    window_new += 1
                    emitted += 1
                    yield st
                    if max_posts and emitted >= max_posts:
                        return
                if not nxt:
                    break
            # A walk that keeps getting pushed back while yielding almost
            # nothing means the IP itself is throttled, not that the page is
            # short. Grinding through escalating 90s..15min cooldowns for hours
            # is worse than an honest, early, clearly-worded stop.
            pushed_back = FB_COOLDOWN.trips() - trips_at_start
            if window_new == 0:
                if pushed_back and emitted == 0:
                    # the very first window returned nothing AND Facebook
                    # pushed back: reporting "no posts found" here would be a
                    # lie that hides a throttled IP
                    raise self._throttled(
                        pushed_back, "the feed walk returned no posts at all")
                return  # this window produced nothing new — history exhausted
            if pushed_back >= 3 and emitted <= 3:
                raise self._throttled(
                    pushed_back,
                    f"the feed walk stopped after only {emitted} post(s)")
            if window_oldest is None:
                return
            if oldest_seen is not None and window_oldest >= oldest_seen:
                return  # not moving backwards — stop before looping forever
            oldest_seen = window_oldest

    # ---------------- comments ----------------

    @staticmethod
    def comment_ids_of(body: str) -> list:
        return list(dict.fromkeys(
            re.findall(r'"id":"(Y29tbWVudD[^"]+)"', body)))

    @staticmethod
    def decode_comment_id(b64: str) -> Optional[str]:
        try:
            return base64.b64decode(b64 + "===").decode(errors="replace")
        except Exception:
            return None

    @staticmethod
    def _b64(raw: str) -> str:
        return base64.b64encode(raw.encode()).decode()

    @staticmethod
    def reply_count_of(node: dict) -> Optional[int]:
        """Direct-reply count Facebook reports for one Comment node
        (`feedback.replies_fields.total_count`). Present on every node and 0
        for a comment with no replies — validated 2026-09-13 on a 503-comment
        reel (4 of its first 10 comments reported 0). Returns None when the
        field is absent, which callers read as "unknown, expand anyway"
        rather than "no replies"."""
        rf = (node.get("feedback") or {}).get("replies_fields")
        if not isinstance(rf, dict):
            return None
        for k in ("total_count", "count"):
            try:
                return max(0, int(rf.get(k)))
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def comment_total(body: str) -> Optional[int]:
        """Facebook's own comment total from a comment-list response
        (`comment_rendering_instance[_for_feed_location].comments.total_count`).
        It includes replies — the reel read 503 = 424 top-level + 79 replies —
        so it is the completeness reference for `stored >= live`, and because
        it arrives on PAGE ONE, a stored thread can be proven complete with a
        single request instead of walking every page. Returns the largest
        value found, or None when the response carries no total."""
        best = None
        for c in FbGuest.parse_stream(body):
            stack = [c.get("data") or {}]
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    for k, v in cur.items():
                        if isinstance(v, dict) and \
                                k.startswith("comment_rendering_instance"):
                            try:
                                n = int((v.get("comments") or {})
                                        .get("total_count"))
                            except (TypeError, ValueError):
                                n = None
                            if n is not None:
                                best = n if best is None else max(best, n)
                        stack.append(v)
                elif isinstance(cur, list):
                    stack.extend(cur)
        return best

    def reply_bodies(self, comment_b64: str, expansion_token: str,
                     page_url: str, max_pages: int = 50, cancel=None):
        """Yield raw response bodies of one comment's hidden replies. The
        expansion token is bound to the comment it came from."""
        dec = self.decode_comment_id(comment_b64) or ""
        reply_fb = "feedback:" + dec.split(":")[-1]
        # `repliesAfterCount` is IGNORED by Facebook: probing a comment with
        # 492 replies (2026-09-13) returned exactly 11 with a cursor for
        # -1, for 600, and for the value the browser itself sends (null).
        # The reply page size is server-fixed, so the only way through a deep
        # thread is `repliesAfterCursor` — one request per ~11 replies. Also
        # verified: `expansionToken` is required (omitting it returns a
        # 255-byte body with zero replies), so replies can only be expanded
        # for a comment that surfaced in a paged response.
        v = {
            "clientKey": None, "expansionToken": expansion_token,
            "feedLocation": "POST_PERMALINK_DIALOG", "focusCommentID": None,
            "repliesAfterCount": None, "repliesAfterCursor": None,
            "repliesBeforeCount": None, "repliesBeforeCursor": None,
            "scale": 1, "useDefaultActor": False,
            "id": self._b64(reply_fb),
        }
        v.update(self.COMMENT_PV)
        seen_cursors = set()
        for _ in range(max_pages):
            body = self._graphql_retry("Depth1CommentsListPaginationQuery",
                                       self.DOC_REPLIES, v, page_url, cancel)
            if not body:
                return
            yield body
            ids = self.comment_ids_of(body)
            m = re.search(r'"end_cursor":"([^"]+)"', body)
            if not ids or not m:
                return
            nxt = m.group(1)
            if nxt in seen_cursors:
                # Facebook handed back a cursor we already consumed: without
                # this guard the loop re-fetches the same page up to max_pages
                # times, burning requests that can never return anything new.
                return
            seen_cursors.add(nxt)
            v["repliesAfterCursor"] = nxt
            v["repliesAfterCount"] = -1

    # ---------------- media extraction ----------------

    @staticmethod
    def story_media(story: dict) -> list:
        """[(kind, url, photo_fbid)] from a Story node's attachments.

        Shapes seen in the wild (validated 2026-09-12):
        - single photo: Photo.photo_image.uri
        - album: styles.attachment.all_subattachments.nodes[].media with
          image.uri (small) / viewer_image.uri (large) per Photo, and album
          videos nested at media.video_grid_renderer.video.
          videoDeliveryLegacyFields.browser_native_{hd,sd}_url
        - single video: playable_url / browser_native_{hd,sd}_url
        """
        candidates = []  # (kind, url, media_id, prefer) — prefer picks hd/viewer
        video_thumbs = {}  # video id/url -> preferred_thumbnail image uri

        def walk(o):
            if isinstance(o, dict):
                tn = o.get("__typename")
                if tn == "Photo":
                    for k in ("viewer_image", "photo_image", "image"):
                        uri = (o.get(k) or {}).get("uri")
                        if isinstance(uri, str) and uri.startswith("http"):
                            # viewer_image is the high-res copy of the same photo
                            candidates.append(("image", uri, o.get("id"),
                                               k == "viewer_image"))
                            break
                # video posters: preferred_thumbnail rides on the Video node
                # (validated on pslatlanta: album videos nest it at
                # media.video_grid_renderer.video.preferred_thumbnail.image.uri)
                if "preferred_thumbnail" in o and (
                        "playable_url" in o or "video_id" in o
                        or o.get("__typename") == "Video"):
                    pt = o.get("preferred_thumbnail")
                    uri = (pt.get("image") or {}).get("uri") \
                        if isinstance(pt, dict) else None
                    if isinstance(uri, str) and uri.startswith("http"):
                        video_thumbs[o.get("video_id") or o.get("id")
                                     or o.get("playable_url") or ""] = uri
                vid_urls = []
                for k in ("playable_url", "playable_url_quality_hd",
                          "browser_native_hd_url", "browser_native_sd_url",
                          "browser_native_hd_download_url",
                          "browser_native_download_url"):
                    v = o.get(k)
                    if isinstance(v, str) and v.startswith("http"):
                        vid_urls.append((k, v))
                if vid_urls:
                    # prefer the hd key, then quality_hd, then the rest
                    order = {"browser_native_hd_url": 0,
                             "playable_url_quality_hd": 1,
                             "browser_native_hd_download_url": 2,
                             "playable_url": 3,
                             "browser_native_sd_url": 4,
                             "browser_native_download_url": 5}
                    vid_urls.sort(key=lambda kv: order.get(kv[0], 9))
                    candidates.append(("video", vid_urls[0][1],
                                       o.get("video_id") or o.get("id"), True))
                    # thumbnail for video albums (if no other video picked)
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for x in o:
                    walk(x)

        # the content-story copy carries the richest attachment payload
        content = ((story.get("comet_sections") or {}).get("content") or {}) \
            .get("story") or {}
        for src in (content.get("attachments") or story.get("attachments") or [],
                    story.get("attachments") or []):
            before = len(candidates)
            walk(src)
            if len(candidates) > before:
                break

        # dedupe: one image per media id (viewer_image wins), one video per id
        by_id = {}
        for kind, url, mid, prefer in candidates:
            key = ("image", mid) if kind == "image" else ("video", url)
            prev = by_id.get(key)
            if prev is None or (prefer and not prev[3]):
                by_id[key] = (kind, url, mid, prefer)
        out = []
        for (kind, _), (kind, url, mid, _p) in by_id.items():
            if kind == "video":
                # match the poster to this video by id, else by exact url key
                poster = video_thumbs.get(mid or "") or video_thumbs.get(url)
                out.append((kind, url, mid, poster))
            else:
                out.append((kind, url, mid, None))
        return out

    # Back-compat shim: story_media used to return 3-tuples and the archive
    # path and tests unpack it. Callers below use the 4-tuple form.
    @classmethod
    def story_media3(cls, story: dict) -> list:
        return [(k, u, m) for k, u, m, _ in cls.story_media(story)]

    @staticmethod
    def story_counts(story: dict) -> dict:
        """Live engagement counts from a feed Story node:
        {'like_count', 'comment_count', 'share_count'} (any may be None).
        Lives in comet_sections.feedback…comet_ufi_summary_and_actions_renderer
        (validated 2026-09-12 on pslatlanta)."""
        fbk = ((((story.get("comet_sections") or {}).get("feedback") or {})
                .get("story") or {}).get("story_ufi_container") or {}) \
            .get("story") or {}
        tgt = ((fbk.get("feedback_context") or {})
               .get("feedback_target_with_context") or {})
        summ = tgt.get("comet_ufi_summary_and_actions_renderer") or {}
        fb = summ.get("feedback") or {}
        return {
            "like_count": ((fb.get("reaction_count") or {}) or {}).get("count"),
            "comment_count": (((fb.get("comment_rendering_instance") or {})
                               .get("comments") or {}) or {}).get("total_count"),
            "share_count": ((fb.get("share_count") or {}) or {}).get("count"),
        }

    def download_media(self, url: str, folder: str, stem: str, kind: str = "image",
                       data_dir: str = "."):
        """Download a fbcdn URL cookie-less (the CDN is public). Returns
        (relative_path, sha256, size)."""
        os.makedirs(folder, exist_ok=True)
        ext = ".mp4" if kind == "video" else ".jpg"
        low = (url or "").lower()
        for cand in (".png", ".webp", ".gif", ".jpg"):
            if cand in low:
                ext = cand
                break
        dest = os.path.join(folder, f"{stem}{ext}")
        with httpx.stream("GET", url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Referer": "https://www.facebook.com/",
        }, timeout=90, follow_redirects=True) as r:
            r.raise_for_status()
            size = 0
            h = hashlib.sha256()
            with open(dest, "wb") as f:
                for chunk in r.iter_bytes(1024 * 1024):
                    f.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
        rel = os.path.relpath(dest, data_dir).replace("\\", "/")
        return rel, h.hexdigest(), size

    def close(self) -> None:
        try:
            self._s.close()
        except Exception:
            pass


class FacebookArchiver:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.token_file = os.path.join(data_dir, "sessions", TOKEN_FILENAME)
        self.media_dir = os.path.join(data_dir, "media")
        os.makedirs(os.path.dirname(self.token_file), exist_ok=True)
        os.makedirs(self.media_dir, exist_ok=True)
        # remember the tuned rate + any cooldown on disk: a server restart
        # (which is what happens right before a re-run) must not reset us to
        # an aggressive rate against an IP Facebook is already throttling
        FB_THROTTLE.bind_state(os.path.join(data_dir, "fb_state.json"))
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
                     cancel: IsCancelledFn = NO_CANCEL,
                     guest: bool = False) -> dict:
        if guest or not self.is_configured():
            return self._archive_page_guest(page_id, amount, progress,
                                            activity=activity, cancel=cancel)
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
        if not self.is_configured():
            return self._refresh_page_guest(source_id, conn, source, progress,
                                            activity=activity, cancel=cancel,
                                            only=only, exclude=exclude)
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
        if not self.is_configured():
            return self._refresh_post_guest(source_id, post_id, progress,
                                            activity=activity, cancel=cancel)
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

    # ---------------- guest archiving (no token, public pages) ----------------

    def _guest_guest(self) -> FbGuest:
        """A per-thread FbGuest (cookie state must not be shared)."""
        return _thread_guest()

    def _guest_source_meta(self, source_id: str) -> Optional[dict]:
        """Stored page_url / page vanity for a guest-archived source."""
        try:
            conn = db.get_conn(self.data_dir, source_id)
            row = conn.execute("SELECT meta FROM sources WHERE id = ?",
                               (source_id,)).fetchone()
            if row and row["meta"]:
                meta = json.loads(row["meta"])
                if meta.get("page_url"):
                    return meta
        except Exception:
            pass
        return None

    def _archive_page_guest(self, page_identifier: str, amount: int,
                            progress: ProgressFn,
                            activity: Optional[ActivityFn] = None,
                            cancel: IsCancelledFn = NO_CANCEL) -> dict:
        """Full guest archive: walk the page feed, then archive every post
        (media + the complete comment tree) with a worker pool."""
        g = self._guest_guest()
        page_url = FbGuest.normalize_page(page_identifier)
        progress(2, f"Loading page (guest) \u2014 {page_url}")
        info = g.page_info(page_url)
        page_id = info["page_id"]
        source_id = f"fb:{page_id}"
        self._save_source_guest(source_id, info)
        progress(5, f"Page loaded: {info.get('name') or page_id} — walking feed\u2026")

        # --- post list walk: chained beforeTime windows (dodges the
        # logged-out cursor depth cap) ---
        stories = []
        for st in g.feed_walk(page_url, page_id, cancel=cancel,
                              max_posts=amount or 0):
            stories.append(st)
            if len(stories) % 9 == 0:
                progress(5 + min(20.0, 20.0 * len(stories) / 2000.0),
                         f"Feed walk: {len(stories)} posts found")
            if amount and len(stories) >= amount:
                break
        if amount and len(stories) > amount:
            stories = stories[:amount]
        if not stories:
            progress(100, "No posts found on this page")
            return {"source_id": source_id, "posts": 0, "new_comments": 0}

        stats = {"archived": 0, "failed": 0, "new_comments": 0}
        failed_posts: List[str] = []
        lock = threading.Lock()
        done = 0

        def work(st):
            pid = st.get("post_id") or "?"
            if activity:
                activity(pid, f"post {pid[-12:]}: media + comments", item=pid)
            try:
                n = self._guest_archive_post(source_id, st, page_url,
                                             cancel=cancel,
                                             activity=activity,
                                             item_name=pid)
                return {"archived": 1, "failed": 0, "new_comments": n}
            except WorkerSkipped:
                raise  # the caller (job runner) records the skip
            except JobCancelled:
                raise
            except Exception as e:
                log.warning("fb guest post %s failed: %s", pid, e)
                with lock:
                    failed_posts.append(pid)
                return {"archived": 0, "failed": 1, "new_comments": 0}
            finally:
                if activity:
                    activity(pid, None)

        with ThreadPoolExecutor(max_workers=max(1, FB_GUEST_WORKERS)) as pool:
            futures = [pool.submit(work, st) for st in stories]
            for fut in as_completed(futures):
                try:
                    r = fut.result()
                except WorkerSkipped as e:
                    r = {"archived": 0, "failed": 1, "new_comments": 0}
                with lock:
                    done += 1
                    stats["archived"] += r["archived"]
                    stats["failed"] += r["failed"]
                    stats["new_comments"] += r["new_comments"]
                    nfail = stats["failed"]
                    progress(25 + 73.0 * done / len(stories),
                             f"Archiving {done}/{len(stories)} posts (guest)"
                             + (f" — {nfail} failed" if nfail else ""))
            if activity:
                activity("_all", None)

        conn = db.get_conn(self.data_dir, source_id)
        conn.execute("UPDATE sources SET last_refreshed = ? WHERE id = ?",
                     (_utcnow(), source_id))
        conn.commit()
        skipped = stats["failed"]
        progress(100, f"Archived {stats['archived']}/{len(stories)} posts (guest)"
                 + (f" ({skipped} skipped)" if skipped else "")
                 + f" — {stats['new_comments']} comments")
        return {"source_id": source_id, "posts": stats["archived"],
                "new_comments": stats["new_comments"],
                "failed_posts": failed_posts}

    def _guest_archive_post(self, source_id: str, story: dict, page_url: str,
                            cancel: IsCancelledFn = NO_CANCEL,
                            progress: Optional[ProgressFn] = None,
                            activity: Optional[ActivityFn] = None,
                            item_name: Optional[str] = None,
                            media_only: bool = False) -> int:
        """Upsert one guest-archived post + its media + the full comment tree.
        Returns how many comments were new. `cancel` is also the skip flag:
        the job watchdog flags a stalled worker's item and this raises
        WorkerSkipped at the next checkpoint for that post only.
        `activity(tile_name, msg, item)` receives live comment counts so the
        UI (and the watchdog timer) show progress during mega-threads.
        `media_only` stops after the media step — used by media repair, where
        re-walking comments would be most of the cost for none of the point."""
        conn = db.get_conn(self.data_dir, source_id)
        g = self._guest_guest()
        post_id_num = story.get("post_id") \
            or FbGuest.decode_story_id(story.get("id") or "")
        if not post_id_num:
            raise FbError("story without post id")
        post_id = f"fb:{post_id_num}"

        content = ((story.get("comet_sections") or {}).get("content") or {}) \
            .get("story") or {}
        # the content-story copy carries message + wwwURL
        rich = content or story
        message = ((rich.get("message") or {}) or {}).get("text") or ""
        permalink = (rich.get("wwwURL") or story.get("permalink_url")
                     or f"https://www.facebook.com/{post_id_num}")
        creation = story.get("creation_time")
        taken_at = None
        if creation:
            taken_at = datetime.fromtimestamp(int(creation), tz=timezone.utc) \
                .isoformat(timespec="seconds")
        feedback_id = None
        fb_raw = (story.get("feedback") or {}).get("id")
        if fb_raw:
            try:
                feedback_id = base64.b64decode(fb_raw + "===").decode().split(":")[-1]
            except Exception:
                feedback_id = post_id_num

        media_items = FbGuest.story_media(story)
        media_items = FbGuest.story_media(story)
        media_type = "text"
        if media_items:
            kinds = {k for k, _, _, _ in media_items}
            media_type = "video" if "video" in kinds else \
                ("album" if len(media_items) > 1 else "image")

        # Link / event / share posts carry no message and no media in the
        # logged-out feed payload, but their own public permalink page serves
        # og:description (the real text) and og:image (the cover or event
        # poster). One throttled request recovers what would otherwise be an
        # empty tile. Best-effort: an empty preview leaves the post as-is.
        preview = {}
        if media_type == "text":
            preview = g.fetch_post_preview(permalink)
            if preview.get("description") and not message:
                message = preview["description"]
                if preview.get("title"):
                    message = f"{preview['title']}\n\n{message}"
            if preview.get("image_url"):
                media_items = list(media_items) + \
                    [("image", preview["image_url"], None, None)]

        counts = FbGuest.story_counts(story)
        # Facebook's own comment total is stored in meta and kept as the
        # reference number for "do we already hold this whole thread?". It
        # must never be overwritten by our own row count: that destroyed the
        # only cheap signal separating a complete thread from a truncated one,
        # so every refresh re-walked everything.
        live_cc = counts.get("comment_count")
        # Carry over what previous walks learned. Without this the fresh meta
        # dict below would erase the completion flag on every archive, and a
        # thread whose total Facebook counts but never serves (hidden from
        # logged-out viewers) would be re-paged from scratch every run.
        prev_meta = {}
        _row = conn.execute("SELECT meta FROM posts WHERE id = ?",
                            (post_id,)).fetchone()
        if _row and _row["meta"]:
            try:
                prev_meta = json.loads(_row["meta"]) or {}
            except Exception:
                prev_meta = {}
        meta = {"guest": True, "feedback_id": feedback_id,
                "live_comment_count": live_cc}
        if preview.get("is_event"):
            meta["link_type"] = "event"
        elif preview:
            meta["link_type"] = "link"
        for _k in ("comments_complete", "walk_total"):
            if _k in prev_meta:
                meta[_k] = prev_meta[_k]
        db.upsert_post(conn, {
            "id": post_id,
            "source_id": source_id,
            "external_id": post_id_num,
            "permalink": permalink,
            "media_type": media_type,
            "caption": message,
            "taken_at": taken_at,
            "like_count": counts.get("like_count"),
            "comment_count": counts.get("comment_count"),
            "share_count": counts.get("share_count"),
            "view_count": None,
            "reactions": None,
            "tags": json.dumps([], ensure_ascii=False),
            "meta": json.dumps(meta, ensure_ascii=False),
            "first_archived_at": _utcnow(),
            "last_refreshed": _utcnow(),
        })

        # --- media download (fbcdn is public, cookie-less) ---
        # Skips verified, unchanged files: a row with local_path set and a
        # recent verified_at was hash-checked on a previous pass, and the
        # source_url matching means the CDN copy is the same asset.
        have_any = conn.execute(
            "SELECT COUNT(*) AS n FROM media_files WHERE post_id = ?",
            (post_id,)).fetchone()["n"] > 0
        have_all = conn.execute(
            "SELECT COUNT(*) AS n FROM media_files WHERE post_id = ? AND local_path IS NULL",
            (post_id,)).fetchone()["n"] == 0
        _check_cancel(cancel)
        if not have_any or not have_all:
            files = []
            folder = os.path.join(self.media_dir, _safe_dir(source_id),
                                  _safe_dir(post_id))
            for i, (kind, url, _pid, poster_url) in enumerate(media_items):
                try:
                    rel, sha, size = g.download_media(url, folder, f"item{i + 1}",
                                                      kind, self.data_dir)
                    files.append({
                        "position": i, "kind": kind, "source_url": url,
                        "local_path": rel, "sha256": sha, "size_bytes": size,
                        "archived_at": _utcnow(),
                    })
                except Exception as e:
                    log.warning("fb guest media %s item%d failed: %s", post_id, i, e)
                    files.append({
                        "position": i, "kind": kind, "source_url": url,
                        "local_path": None, "sha256": None, "size_bytes": None,
                        "archived_at": _utcnow(),
                    })
                # video poster: cheap second download of the still image so
                # archive tiles show a frame instead of an empty video box
                if kind == "video" and poster_url and files[-1]["local_path"]:
                    try:
                        prel, _ps, _pz = g.download_media(
                            poster_url, folder, f"item{i + 1}_poster",
                            "image", self.data_dir)
                        files[-1]["poster_path"] = prel
                        files[-1]["poster_url"] = poster_url
                    except Exception as e:
                        log.warning("fb guest poster %s item%d failed: %s",
                                    post_id, i, e)
                        files[-1]["poster_url"] = poster_url
            if files or media_items:
                db.replace_media(conn, post_id, files)

        # A post the parser typed as media but that ends up holding no usable
        # file is exactly the silent gap that left 1,290 posts of a 1,555-post
        # archive with no media while every refresh reported success: the post
        # row looked archived, so nothing ever revisited it. Say so out loud,
        # and count the attempt so media repair can report what it cannot fix
        # instead of re-requesting it on every run forever.
        if media_type == "text":
            meta.pop("media_repair_attempts", None)
        else:
            held = conn.execute(
                "SELECT COUNT(*) AS n FROM media_files WHERE post_id = ? "
                "AND local_path IS NOT NULL", (post_id,)).fetchone()["n"]
            if held:
                meta.pop("media_repair_attempts", None)
            else:
                meta["media_repair_attempts"] = \
                    int(prev_meta.get("media_repair_attempts") or 0) + 1
                log.warning(
                    "fb guest media %s: typed %s but stored no file "
                    "(attempt %d, %d item(s) offered)",
                    post_id, media_type, meta["media_repair_attempts"],
                    len(media_items))
            conn.execute("UPDATE posts SET meta = ? WHERE id = ?",
                         (json.dumps(meta, ensure_ascii=False), post_id))
            conn.commit()

        # --- media-only pass: media repair is not here for the comments ---
        if media_only:
            return 0

        # --- full comment walk ---
        # Skipped when the thread is provably settled: re-walking a stored
        # thread burns one limiter-paced request per comment page (and per
        # reply thread) and stores nothing. See _comments_complete for the
        # three ways a thread counts as complete.
        _check_cancel(cancel)
        if self._comments_complete(conn, post_id, {"comment_count": live_cc}):
            conn.commit()
            return 0

        def comment_tick(n: int) -> None:
            if activity:
                activity(item_name or post_id_num,
                         f"post {(item_name or post_id_num)[-12:]}: "
                         f"{n} comments", item=item_name or post_id_num)

        new_comments, walk_complete, walk_total = self._guest_comment_walk_nodes(
            source_id, post_id, post_id_num, feedback_id or post_id_num,
            page_url, cancel=cancel, tick=comment_tick)
        # Show Facebook's live engagement number (same semantics as the
        # Instagram side); fall back to what we actually hold when the feed
        # payload carried no count.
        n_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM comments WHERE post_id = ?",
            (post_id,)).fetchone()["n"]
        shown = live_cc if live_cc is not None else n_rows
        meta["live_comment_count"] = live_cc
        # What the walk itself learned: the comment list's own total (the feed
        # story omits one for most posts) and whether it reached the end of the
        # thread. Kept alongside — not instead of — Facebook's feed count.
        if walk_total is not None:
            meta["walk_total"] = walk_total
        meta["comments_complete"] = bool(walk_complete)
        conn.execute("UPDATE posts SET comment_count = ?, meta = ? WHERE id = ?",
                     (shown, json.dumps(meta, ensure_ascii=False), post_id))
        conn.commit()
        return new_comments

    def _comments_complete(self, conn, post_id: str,
                           live_counts: Optional[dict] = None) -> bool:
        """True when re-walking this post's comments would cost dozens of
        requests and store nothing. Three ways to know:

          1. we hold at least this much: the fresh feed count if the post was
             in the walk, else the last walk's own total;
          2. the last walk ran to the natural end of the thread and Facebook
             has not since reported a bigger one. This is what stops threads
             that are *unreachable* from being re-paged forever — comments
             hidden from logged-out viewers are counted by total_count but
             never served, so the reel at 1392342683082048 sits at 494 of 503
             and cost 43 requests on every run for no gain;
          3. otherwise unknown — an unknown count is never "complete".

        `live_counts` is a fresh feed payload's counts when the post was in
        the walk; otherwise what the last archive recorded is used.
        """
        row = conn.execute("SELECT comment_count, meta FROM posts WHERE id = ?",
                           (post_id,)).fetchone()
        if row is None:
            return False
        try:
            meta = json.loads(row["meta"] or "{}") or {}
        except Exception:
            meta = {}
        stored = conn.execute(
            "SELECT COUNT(*) AS n FROM comments WHERE post_id = ?",
            (post_id,)).fetchone()["n"]

        def as_int(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        # a fresh feed count is authoritative when we have one; otherwise the
        # number the last archive recorded
        reported = None
        if live_counts is not None:
            reported = as_int(live_counts.get("comment_count"))
        if reported is None:
            reported = as_int(meta.get("live_comment_count"))
        if reported is not None and stored >= reported:
            return True

        # a finished walk settles the thread unless Facebook reports more
        walk_total = as_int(meta.get("walk_total"))
        if meta.get("comments_complete") and walk_total is not None:
            ref = reported if reported is not None else walk_total
            if ref <= walk_total:
                return True

        # nothing recorded beyond the post's own number (posts archived before
        # the walk started recording totals): fall back to it, as before
        if reported is None:
            col = as_int(row["comment_count"])
            if col is not None and stored >= col:
                return True
        return False

    def _guest_comment_walk_nodes(self, source_id: str, post_id: str,
                                  post_id_num: str, feedback_id: str,
                                  page_url: str,
                                  cancel: IsCancelledFn = NO_CANCEL,
                                  tick: Optional[Callable[[int], None]] = None
                                  ) -> int:
        """Full comment tree for one post, logged-out: paginate the top-level
        list (10/page), ingest every Comment node (text, author, timestamp),
        then expand each comment's hidden replies via its own expansion token.
        Upserts per page, so a cancelled mega-walk keeps what it got.
        `tick(total_so_far)` fires after every page + reply expansion batch.

        Returns `(new_count, complete, live_total)`:
          complete   — the walk reached the natural end of the thread (or
                       proved it was already fully stored) rather than being
                       cut short by throttling, a repeated cursor or the page
                       cap. Recorded on the post so the next pass knows.
          live_total — Facebook's own comment total, learned from the comment
                       list itself (the feed story usually omits it)."""
        conn = db.get_conn(self.data_dir, source_id)
        g = self._guest_guest()
        new_count = 0
        seen_count = 0  # every node processed, new or already stored — this is
        now = _utcnow()  # what the live tile should show, since re-archives

        def ingest_node(node: dict, parent_legacy: Optional[str]) -> Optional[str]:  # legitimately store nothing new
            nonlocal new_count, seen_count
            cid = node.get("id") or ""
            legacy = node.get("legacy_fbid") \
                or FbGuest.decode_comment_id(cid) or ""
            if ":" in legacy:
                legacy = legacy.split(":")[-1]
            if not legacy:
                return None
            seen_count += 1
            author = node.get("author") or {}
            aid = author.get("id")
            aname = author.get("name")
            aurl = author.get("url")
            body = ((node.get("body") or {}) or {}).get("text") or ""
            created = node.get("created_time")
            db.upsert_comment_author(conn, "facebook", aid, None, aname, aurl, now)
            first = db.upsert_comment(conn, {
                "id": f"fb:{legacy}",
                "post_id": post_id,
                "external_id": legacy,
                "parent_external_id": parent_legacy,
                "author_id": f"fb:{aid}" if aid else None,
                "author_name": aname,
                "author_username": None,
                "author_url": aurl,
                "text": body,
                "media_kind": None,
                "media_url": None,
                "media_path": None,
                "media_sha256": None,
                "created_at": (datetime.fromtimestamp(int(created), tz=timezone.utc)
                               .isoformat(timespec="seconds") if created else None),
                "first_archived_at": now,
                "last_refreshed": now,
            })
            if first:
                new_count += 1
            return legacy

        # de-duplicated full Comment nodes of one response body
        def comment_nodes(body: str) -> dict:
            uniq = {}
            for c in FbGuest.parse_stream(body):
                stack = [c.get("data") or {}]
                while stack:
                    cur = stack.pop()
                    if isinstance(cur, dict):
                        if (cur.get("__typename") == "Comment"
                                and "body" in cur and "author" in cur):
                            nid = cur.get("id")
                            if nid and nid not in uniq:
                                uniq[nid] = cur
                        stack.extend(cur.values())
                    elif isinstance(cur, list):
                        stack.extend(cur)
            return uniq

        # Direct replies we already hold, per parent comment fbid. Lets the
        # walk skip an expansion request for reply threads that are complete.
        stored_replies = {}
        for r in conn.execute(
                "SELECT parent_external_id AS pid, COUNT(*) AS n FROM comments "
                "WHERE post_id = ? AND parent_external_id IS NOT NULL "
                "GROUP BY parent_external_id", (post_id,)).fetchall():
            if r["pid"]:
                stored_replies[r["pid"]] = r["n"]

        exp_used = 0      # reply-expansion requests actually issued
        exp_skipped = 0   # requests avoided (no replies / already stored)

        def stored_total() -> int:
            return conn.execute(
                "SELECT COUNT(*) AS n FROM comments WHERE post_id = ?",
                (post_id,)).fetchone()["n"]

        def expand_replies(body: str, nid: str, node: dict) -> None:
            """Fetch + ingest a comment's hidden replies via its own expansion
            token. Tokens live in a sibling renderer object of the comment in
            the raw stream (not inside the Comment node itself), so we scan the
            raw body: take the token inside the window following the comment's
            own id — the pairing validated in probing.

            Skipped outright when Facebook reports the comment has no replies,
            or when we already hold its full reply count. This matters more
            than anything else in the walk: Facebook emits an expansion token
            for comments with NO replies too (4 of the 10 on the reel's first
            page), so the old unconditional expansion fired one limiter-paced
            request per comment per page — ~40% of them guaranteed to return
            nothing — which is what made big threads crawl for hours and trip
            the rate limiter that every worker then had to wait out."""
            nonlocal exp_used, exp_skipped
            parent_legacy = (FbGuest.decode_comment_id(nid) or "").split(":")[-1]
            if not parent_legacy:
                return
            expected = FbGuest.reply_count_of(node)
            if expected == 0:
                exp_skipped += 1
                return
            if expected is not None and \
                    stored_replies.get(parent_legacy, 0) >= expected:
                exp_skipped += 1
                return
            i = body.find(f'"id":"{nid}"')
            if i < 0:
                return
            seg = body[i: i + 2500]
            m = re.search(r'"expansion_token":"([^"]+)"', seg)
            if not m:
                return
            exp_used += 1
            for rbody in g.reply_bodies(nid, m.group(1), page_url, cancel=cancel):
                before = new_count
                for rn in comment_nodes(rbody).values():
                    ingest_node(rn, parent_legacy)
                # keep the completeness map honest as new replies land, so a
                # later page never re-expands a thread this walk completed
                stored_replies[parent_legacy] = \
                    stored_replies.get(parent_legacy, 0) + (new_count - before)
                conn.commit()
                if tick:
                    tick(seen_count)  # fire during expansion too, so the live
                    # tile advances on mega-threads where one page's replies
                    # take many minutes

        fb_target = f"feedback:{feedback_id}"
        fb_b64 = FbGuest._b64(fb_target)
        cursor = None
        pages = 0
        seen_cursors = set()
        live_total = None
        complete = False
        trips_at_walk = FB_COOLDOWN.trips()
        while pages < FB_GUEST_MAX_COMMENT_PAGES:
            _check_cancel(cancel)
            if cursor is None:
                v = {
                    "commentsIntentToken": FbGuest.INTENT_ALL_COMMENTS,
                    "feedLocation": "POST_PERMALINK_DIALOG", "feedbackSource": 2,
                    "focusCommentID": None, "scale": 1,
                    "useDefaultActor": False, "id": fb_b64,
                }
                name, doc = "CommentListComponentsRootQuery", FbGuest.DOC_COMMENTS
            else:
                v = {
                    "commentsAfterCount": -1, "commentsAfterCursor": cursor,
                    "commentsBeforeCount": None, "commentsBeforeCursor": None,
                    "commentsIntentToken": FbGuest.INTENT_ALL_COMMENTS,
                    "feedLocation": "POST_PERMALINK_DIALOG",
                    "focusCommentID": None, "scale": 1,
                    "targetDialect": None, "useDefaultActor": False,
                    "id": fb_b64,
                }
                name, doc = ("CommentsListComponentsPaginationQuery",
                             FbGuest.DOC_COMMENTS_PAGE)
            v.update(FbGuest.COMMENT_PV)
            body = g._graphql_retry(name, doc, v, page_url, cancel)
            if not body:
                # Nothing came back. If Facebook pushed back repeatedly and we
                # have not stored a single comment for this post, the thread is
                # not empty — the IP is throttled. Returning quietly here is
                # how a run could "succeed" while storing nothing.
                pushed = FB_COOLDOWN.trips() - trips_at_walk
                if pushed >= 3 and seen_count == 0:
                    raise FbGuest._throttled(
                        pushed,
                        f"the comment walk for post {post_id_num} stored "
                        "nothing")
                break
            pages += 1
            uniq = comment_nodes(body)
            for n in uniq.values():
                ingest_node(n, None)
            total = FbGuest.comment_total(body)
            if total is not None:
                live_total = total if live_total is None else max(live_total, total)
            if live_total and stored_total() >= live_total:
                # Page one just proved we already hold Facebook's whole thread
                # (its total includes replies). Stop before paging or expanding:
                # this is what turns re-archiving a stored 500-comment thread
                # from ~50 limiter-paced requests into one.
                if tick:
                    tick(seen_count)
                complete = True
                break
            for nid, node in uniq.items():
                _check_cancel(cancel)
                expand_replies(body, nid, node)
            if tick:
                tick(seen_count)
            m = re.search(r'"end_cursor":"([^"]+)"', body)
            nxt = m.group(1) if m else None
            if not nxt:
                complete = True   # no next page: the thread ended, untruncated
                break
            if not uniq:
                # Facebook handed back a cursor but no comments at all. That is
                # a soft-throttled partial response, NOT the end of the thread
                # — marking it complete here would record a truncated thread as
                # settled and the comments past it would never be fetched.
                log.warning("fb comment walk %s: page %d carried a cursor but "
                            "no comments — leaving the walk incomplete",
                            post_id_num, pages)
                break
            if nxt in seen_cursors:
                log.warning("fb comment walk %s: cursor did not advance at "
                            "page %d — stopping (it would re-fetch the same "
                            "page until the page cap)", post_id_num, pages)
                break
            seen_cursors.add(nxt)
            cursor = nxt
            conn.commit()
        conn.commit()
        log.info("fb comment walk %s: %d page(s), %d reply expansion(s) "
                 "(%d skipped), live total %s, complete=%s",
                 post_id_num, pages, exp_used, exp_skipped, live_total,
                 complete)
        return new_count, complete, live_total

    def _save_source_guest(self, source_id: str, info: dict) -> None:
        """Persist the source row from guest page-info (no token)."""
        conn = db.get_conn(self.data_dir, source_id)
        pic_url = info.get("profile_pic_url")
        pic_path = pic_hash = None
        if pic_url:
            try:
                g = self._guest_guest()
                pic_path, pic_hash, _ = g.download_media(
                    pic_url, os.path.join(self.media_dir, _safe_dir(source_id)),
                    "profile", "image", self.data_dir)
            except Exception:
                pass
        db.upsert_source(conn, {
            "id": source_id,
            "platform": "facebook",
            "external_id": info.get("page_id"),
            "username": (info.get("page_url") or "").rstrip("/").split("/")[-1],
            "name": info.get("name") or info.get("page_id"),
            "profile_url": info.get("page_url"),
            "profile_pic_url": pic_url,
            "profile_pic_path": pic_path,
            "profile_pic_sha256": pic_hash,
            "meta": json.dumps({
                "guest": True,
                "page_url": info.get("page_url"),
                "follower_count": info.get("follower_count"),
            }, ensure_ascii=False),
            "created_at": _utcnow(),
            "last_refreshed": _utcnow(),
        })

    def rerun_failed(self, source_id: str, post_ids: list,
                     progress: ProgressFn = NOOP,
                     activity: Optional[ActivityFn] = None,
                     cancel: IsCancelledFn = NO_CANCEL) -> dict:
        """Re-archive specific posts that failed or were auto-skipped in a
        previous run (watchdog stalls, transient errors). Walks the page feed
        until every wanted post is found (or the feed ends), re-archiving
        matches; posts no longer in the feed are reported as not_found."""
        conn = db.get_conn(self.data_dir, source_id)
        source = db.get_source(conn, source_id)
        if source is None or source["platform"] != "facebook":
            raise FbError("Source not found")
        meta = self._guest_source_meta(source_id)
        page_url = (meta or {}).get("page_url") \
            or FbGuest.normalize_page(source["username"] or source["external_id"])
        g = self._guest_guest()
        page_id = source["external_id"]

        wanted = {str(p).split(":", 1)[-1] for p in post_ids}
        found: Dict[str, dict] = {}
        progress(2, f"Looking for {len(wanted)} post(s) in the feed\u2026")
        for stories, nxt in g.feed_pages(page_url, page_id, cancel=cancel):
            for st in stories:
                pid = st.get("post_id")
                if pid in wanted and pid not in found:
                    found[pid] = st
            progress(5 + min(40.0, 40.0 * (len(found) / max(len(wanted), 1))),
                     f"Found {len(found)}/{len(wanted)} post(s) so far")
            if len(found) >= len(wanted):
                break
            if not nxt:
                break

        ok, failed, not_found = 0, [], sorted(wanted - set(found))
        done = 0
        for pid, st in found.items():
            _check_cancel(cancel)
            if activity:
                activity(pid, f"post {pid[-12:]}: rerun")
            try:
                self._guest_archive_post(source_id, st, page_url, cancel=cancel)
                ok += 1
            except WorkerSkipped:
                raise
            except Exception as e:
                log.warning("rerun %s failed: %s", pid, e)
                failed.append(pid)
            finally:
                done += 1
                if activity:
                    activity(pid, None)
                progress(45 + 55.0 * done / max(len(found), 1),
                         f"Rerun: {ok} ok"
                         + (f", {len(failed)} failed" if failed else ""))

        msg = f"Rerun complete — {ok} re-archived"
        if failed:
            msg += f", {len(failed)} failed again"
        if not_found:
            msg += f", {len(not_found)} not in feed anymore"
        progress(100, msg)
        return {"source_id": source_id, "posts": ok,
                "failed_posts": failed, "not_found": not_found,
                "new_comments": 0}

    def _refresh_page_guest(self, source_id, conn, source, progress,
                            activity=None, cancel=NO_CANCEL,
                            only=None, exclude=None) -> dict:
        """Guest refresh, mirroring the Instagram flow:
          1. feed walk picks up new posts (and live counts for seen ones)
          2. bulk integrity: re-hash local media, clear broken files
          3. count diff: only posts whose live like/comment/share counts
             changed (or whose media needs repair) get the full re-archive
          4. comment sweep for every archived post (cheap, idempotent)
        """
        g = self._guest_guest()
        meta = self._guest_source_meta(source_id)
        page_url = (meta or {}).get("page_url") \
            or FbGuest.normalize_page(source["username"] or source["external_id"])
        page_id = source["external_id"]
        progress(2, "Guest refresh — walking feed for new posts\u2026")

        # newest posts only (2 windows ≈ 16 recent posts — refresh catches
        # new posts without ballooning; the count-diff applies to posts the
        # feed still serves)
        fresh = []
        fresh_by_id = {}
        try:
            for st in g.feed_walk(page_url, page_id, cancel=cancel):
                pid = st.get("post_id")
                if pid and pid not in fresh_by_id:
                    fresh_by_id[pid] = st
                if len(fresh_by_id) >= 16:
                    break
            fresh = list(fresh_by_id.values())
        except FbError:
            # the walk was throttled into yielding nothing — surface it rather
            # than reporting a clean refresh that silently missed new posts
            raise
        except Exception as e:
            log.warning("guest refresh feed walk failed: %s", e)

        rows = conn.execute(
            """SELECT external_id, like_count, comment_count, share_count
               FROM posts WHERE source_id = ? ORDER BY taken_at DESC""",
            (source_id,)).fetchall()
        all_ids = [r["external_id"] for r in rows]
        if only:
            wanted = {str(x).split(":", 1)[-1] for x in only}
            all_ids = [p for p in all_ids if p in wanted]
        if exclude:
            skip = {str(x).split(":", 1)[-1] for x in exclude}
            all_ids = [p for p in all_ids if p not in skip]

        # --- 1. archive genuinely new posts from the walk ---
        known = {r["external_id"] for r in rows}
        new_posts = [st for st in fresh
                     if (st.get("post_id")) and st["post_id"] not in known]
        done = 0
        if new_posts:
            for st in new_posts:
                _check_cancel(cancel)
                try:
                    self._guest_archive_post(source_id, st, page_url)
                except Exception as e:
                    log.warning("guest refresh new post failed: %s", e)
                done += 1
                progress(2 + 8.0 * done / len(new_posts),
                         f"New posts archived: {done}/{len(new_posts)}")

        # --- 2. bulk integrity: re-hash local media, clear broken files ---
        ok, repaired_files = integrity.verify_source(
            conn, self.data_dir, source_id, progress=progress,
            base=10.0, total_steps=8.0)

        # --- 3. count diff on posts the feed still serves ---
        archived_counts = {r["external_id"]: r for r in rows}
        # live counts from the walk, reused by the comment sweep below
        live_counts = {pid: FbGuest.story_counts(st)
                       for pid, st in fresh_by_id.items()}
        stale = []
        for pid, live in live_counts.items():
            if pid not in known or pid not in all_ids:
                continue
            arch = archived_counts[pid]
            if (live.get("like_count") != arch["like_count"]
                    or live.get("comment_count") != arch["comment_count"]
                    or live.get("share_count") != arch["share_count"]):
                stale.append(pid)
        # posts with cleared (corrupt/missing) media always need re-download
        cleared = {r["post_id"].split(":", 1)[1] for r in conn.execute(
            """SELECT DISTINCT mf.post_id FROM media_files mf
               JOIN posts p ON p.id = mf.post_id
               WHERE p.source_id = ? AND mf.local_path IS NULL""",
            (source_id,),
        ).fetchall()}
        for pid in cleared:
            if pid not in stale:
                stale.append(pid)

        requeued = 0
        if stale:
            progress(20, f"{len(stale)} post(s) changed since archive — "
                     "re-archiving")
            done = 0
            for pid in stale:
                _check_cancel(cancel)
                st = fresh_by_id.get(pid)
                if st is None:
                    continue  # not in the served feed anymore; comment sweep covers it
                try:
                    self._guest_archive_post(source_id, st, page_url)
                    requeued += 1
                except Exception as e:
                    log.warning("guest refresh re-archive %s failed: %s", pid, e)
                done += 1
                progress(20 + 15.0 * done / len(stale),
                         f"Re-archiving changed posts: {done}/{len(stale)}")

        # --- 4. comment sweep over archived posts (parallel) ---
        # each post needs its own feedback id; recover from meta (read on the
        # calling thread — the worker pool gets plain tuples). Posts whose
        # stored thread already covers Facebook's count are skipped outright:
        # re-walking a complete thread costs dozens of requests, stores
        # nothing, and is what made refreshes trip the limiter.
        sweep = []
        skipped_complete = 0
        for ext_id in all_ids:
            post_key = f"fb:{ext_id}"
            feedback = ext_id  # posts: feedback id == post id
            row = conn.execute("SELECT meta FROM posts WHERE id = ?",
                               (post_key,)).fetchone()
            if row and row["meta"]:
                try:
                    m = json.loads(row["meta"])
                    if m.get("feedback_id"):
                        feedback = m["feedback_id"]
                except Exception:
                    pass
            if self._comments_complete(conn, post_key, live_counts.get(ext_id)):
                skipped_complete += 1
                continue
            sweep.append((ext_id, feedback))
        if skipped_complete:
            log.info("fb guest refresh: skipped %d already-complete post(s), "
                     "sweeping %d", skipped_complete, len(sweep))
            progress(35, f"Comment sweep: {len(sweep)} post(s) need comments "
                     f"({skipped_complete} already complete)")

        new_comments = 0
        cdone = 0
        cfailed = 0
        lock = threading.Lock()

        def cwork(item):
            ext_id, feedback = item
            nonlocal new_comments, cdone, cfailed
            tile = f"c{ext_id}"
            try:
                def tick(n: int) -> None:
                    if activity:
                        activity(tile, f"post {ext_id[-12:]}: {n} comments",
                                 item=tile)
                n, _complete, _total = self._guest_comment_walk_nodes(
                    source_id, f"fb:{ext_id}", ext_id, feedback,
                    page_url, cancel=cancel, tick=tick)
                with lock:
                    new_comments += n
                    cdone += 1
                    progress(36 + 62.0 * cdone / max(len(sweep), 1),
                             f"Comment sweep {cdone}/{len(sweep)} posts"
                             + (f" — {cfailed} failed" if cfailed else ""))
            except WorkerSkipped:
                with lock:
                    cdone += 1
                    progress(36 + 62.0 * cdone / max(len(sweep), 1),
                             f"Comment sweep {cdone}/{len(sweep)} posts"
                             " (1 skipped)")
            except JobCancelled:
                raise  # a cancelled run must stop, not be counted as a failure
            except FbError:
                raise  # throttled into uselessness — abort the sweep, say so
            except Exception as e:
                # one bad thread must not abort the whole sweep — but log the
                # full stack: this path silently lost comments before
                log.warning("guest refresh sweep %s failed: %s\n%s", ext_id, e,
                            traceback.format_exc())
                with lock:
                    cfailed += 1
                    cdone += 1
                    progress(36 + 62.0 * cdone / max(len(sweep), 1),
                             f"Comment sweep {cdone}/{len(sweep)} posts"
                             f" — {cfailed} failed")
            finally:
                if activity:
                    activity(f"c{ext_id}", None)

        with ThreadPoolExecutor(max_workers=max(1, FB_GUEST_WORKERS)) as pool:
            list(pool.map(cwork, sweep))

        conn.execute("UPDATE sources SET last_refreshed = ? WHERE id = ?",
                     (_utcnow(), source_id))
        conn.commit()
        msg = (f"Guest refresh complete — {new_comments} new comment(s)"
               + (f", {len(new_posts)} new post(s)" if new_posts else ""))
        if requeued:
            msg += f", {requeued} updated"
        if skipped_complete:
            msg += f", {skipped_complete} already complete"
        if repaired_files:
            msg += f", {repaired_files} media repaired"
        progress(100, msg)
        return {"source_id": source_id, "posts": len(all_ids),
                "new_comments": new_comments,
                "repaired_media": repaired_files}

    def _refresh_post_guest(self, source_id: str, post_id: str,
                            progress: ProgressFn,
                            activity=None, cancel=NO_CANCEL) -> dict:
        """Guest refresh of one post: comment sweep only (the feed payload is
        the only source of post fields, and refreshing comments is the point)."""
        conn = db.get_conn(self.data_dir, source_id)
        source = db.get_source(conn, source_id)
        meta = self._guest_source_meta(source_id)
        page_url = (meta or {}).get("page_url") \
            or FbGuest.normalize_page(source["username"] or source["external_id"])
        ext_id = post_id.split(":", 1)[-1]
        feedback = ext_id
        row = conn.execute("SELECT meta FROM posts WHERE id = ?",
                           (post_id,)).fetchone()
        if row and row["meta"]:
            try:
                m = json.loads(row["meta"])
                feedback = m.get("feedback_id") or ext_id
            except Exception:
                pass
        progress(20, f"Sweeping comments of {ext_id} (guest)\u2026")
        n, _complete, _total = self._guest_comment_walk_nodes(
            source_id, post_id, ext_id, feedback, page_url, cancel=cancel)
        n_rows = conn.execute("SELECT COUNT(*) AS n FROM comments WHERE post_id = ?",
                              (post_id,)).fetchone()["n"]
        conn.execute("UPDATE posts SET comment_count = ? WHERE id = ?",
                     (n_rows, post_id))
        conn.commit()
        progress(100, f"Guest refresh complete — {n} new comment(s)")
        return {"source_id": source_id, "posts": 1, "new_comments": n}

    # ---------------- media repair ----------------

    def _touch_post_counts(self, conn, post_id: str, story: dict) -> bool:
        """Refresh one post's live engagement counts from a feed story.

        Free of extra requests — the walk already carries the payload — and it
        is what stops `_comments_complete` from judging a thread settled
        against a number recorded days ago. Every post the walk passes gets a
        current count, so late comments on old posts become visible again.
        Returns True when anything changed."""
        live = FbGuest.story_counts(story)
        row = conn.execute(
            "SELECT like_count, comment_count, share_count, meta FROM posts "
            "WHERE id = ?", (post_id,)).fetchone()
        if row is None:
            return False
        try:
            meta = json.loads(row["meta"] or "{}") or {}
        except Exception:
            meta = {}
        # A missing count in this payload must never overwrite a recorded one:
        # the feed omits numbers for some posts, and blanking them would make
        # `_comments_complete` lose its only reference point.
        picks = {k: (live[k] if live.get(k) is not None else row[k])
                 for k in ("like_count", "comment_count", "share_count")}
        changed = False
        if live.get("comment_count") is not None \
                and meta.get("live_comment_count") != live["comment_count"]:
            meta["live_comment_count"] = live["comment_count"]
            changed = True
        if any(picks[k] != row[k] for k in picks):
            changed = True
        if not changed:
            return False
        conn.execute(
            "UPDATE posts SET like_count = ?, comment_count = ?, "
            "share_count = ?, meta = ? WHERE id = ?",
            (picks["like_count"], picks["comment_count"], picks["share_count"],
             json.dumps(meta, ensure_ascii=False), post_id))
        return True

    def _guest_repair_media(self, source_id: str, progress: ProgressFn = NOOP,
                            activity: Optional[ActivityFn] = None,
                            cancel: IsCancelledFn = NO_CANCEL,
                            max_posts: int = 0, only=None) -> dict:
        """Re-fetch media for archived posts that hold no usable file.

        The refresh only ever hands `_guest_archive_post` the newest posts the
        feed walk returns plus brand-new ones, so a post that ended up without
        media was unreachable by design: nothing re-requested it, and
        `integrity.verify_source` can only inspect rows that already exist — a
        post with no rows is invisible to it. That is how 1,290 of this
        archive's 1,555 posts sat with no media at all while every refresh
        reported success.

        Walks the page feed, which is the cheapest way to reach any depth
        (3 posts per request, versus 1 for a per-post fetch), and re-archives
        only the posts that are missing media, with the comment walk
        suppressed so this is media work only. Posts passed on the way get
        their live counts refreshed for free, which is also what un-freezes
        threads being judged against a stale number.
        """
        conn = db.get_conn(self.data_dir, source_id)
        source = db.get_source(conn, source_id)
        src_meta = self._guest_source_meta(source_id)
        page_url = (src_meta or {}).get("page_url") \
            or FbGuest.normalize_page(source["username"] or source["external_id"])
        page_id = source["external_id"]
        g = self._guest_guest()

        # ---- Phase A: permalink backfill — no feed walk, no GraphQL ----
        # Empty text posts (link/event/share) get caption + cover from their
        # public permalink og: tags; video posts without a stored poster get
        # it from the same og:image. One page request per post, paced by the
        # throttle. Cheap and it reaches every archived post regardless of
        # feed depth.
        backfilled = posters = 0
        text_rows = conn.execute(
            """SELECT p.id, p.external_id, p.permalink, p.caption FROM posts p
               WHERE COALESCE(p.media_type, 'text') = 'text'
                 AND (p.caption IS NULL OR p.caption = '')
                 AND p.permalink LIKE 'http%'
                 AND p.id NOT LIKE 'fb:_I%'"""
        ).fetchall()
        video_rows = conn.execute(
            """SELECT p.id, p.external_id, p.permalink FROM posts p
               JOIN media_files mf ON mf.post_id = p.id AND mf.kind = 'video'
               WHERE (mf.poster_path IS NULL OR mf.poster_path = '')
                 AND p.permalink LIKE 'http%'"""
        ).fetchall()
        phase_a = len(text_rows) + len(video_rows)
        if phase_a:
            progress(2, f"Backfill: {phase_a} post(s) to recover from permalinks…")
        for i, r in enumerate(text_rows):
            _check_cancel(cancel)
            tile = f"b{r['external_id']}"
            if activity:
                activity(tile, f"post {r['external_id'][-12:]}: recover text/cover",
                         item=tile)
            try:
                prev = g.fetch_post_preview(r["permalink"])
                if not prev:
                    continue
                row = conn.execute(
                    "SELECT meta, caption FROM posts WHERE id = ?",
                    (r["id"],)).fetchone()
                if not row:
                    continue
                caption = row["caption"] or ""
                if not caption and prev.get("description"):
                    caption = prev["description"]
                    if prev.get("title"):
                        caption = f"{prev['title']}\n\n{caption}"
                try:
                    meta = json.loads(row["meta"] or "{}") or {}
                except Exception:
                    meta = {}
                meta["link_type"] = "event" if prev.get("is_event") else "link"
                conn.execute(
                    "UPDATE posts SET caption = ?, meta = ? WHERE id = ?",
                    (caption, json.dumps(meta, ensure_ascii=False), r["id"]))
                backfilled += 1
                if prev.get("image_url") and not conn.execute(
                        "SELECT 1 FROM media_files WHERE post_id = ?",
                        (r["id"],)).fetchone():
                    folder = os.path.join(self.media_dir, _safe_dir(source_id),
                                          _safe_dir(r["id"]))
                    try:
                        rel, sha, size = g.download_media(
                            prev["image_url"], folder, "cover", "image",
                            self.data_dir)
                        db.replace_media(conn, r["id"], [{
                            "position": 0, "kind": "image",
                            "source_url": prev["image_url"],
                            "local_path": rel, "sha256": sha,
                            "size_bytes": size, "archived_at": _utcnow(),
                        }])
                    except Exception as e:
                        log.warning("fb backfill cover %s failed: %s",
                                    r["id"], e)
            finally:
                if activity:
                    activity(tile, None)
            progress(2 + 20.0 * (i + 1) / phase_a,
                     f"Backfill {i + 1}/{phase_a}: text/cover posts")
        for i, r in enumerate(video_rows):
            _check_cancel(cancel)
            tile = f"p{r['external_id']}"
            if activity:
                activity(tile, f"post {r['external_id'][-12:]}: video poster",
                         item=tile)
            try:
                prev = g.fetch_post_preview(r["permalink"])
                img = (prev or {}).get("image_url")
                if not img:
                    continue
                mrow = conn.execute(
                    """SELECT mf.id FROM media_files mf
                       JOIN posts p ON p.id = mf.post_id
                       WHERE p.id = ? AND mf.kind = 'video'
                         AND (mf.poster_path IS NULL OR mf.poster_path = '')
                       ORDER BY mf.position LIMIT 1""",
                    (r["id"],)).fetchone()
                if not mrow:
                    continue
                folder = os.path.join(self.media_dir, _safe_dir(source_id),
                                      _safe_dir(r["id"]))
                rel, _s, _z = g.download_media(img, folder, "poster",
                                               "image", self.data_dir)
                conn.execute(
                    "UPDATE media_files SET poster_path = ?, poster_url = ? "
                    "WHERE id = ?", (rel, img, mrow["id"]))
                posters += 1
            except Exception as e:
                log.warning("fb backfill poster %s failed: %s", r["id"], e)
            finally:
                if activity:
                    activity(tile, None)
            progress(2 + 20.0 * (len(text_rows) + i + 1) / phase_a,
                     f"Backfill {len(text_rows) + i + 1}/{phase_a}: video posters")
        if phase_a:
            conn.commit()
            progress(23, f"Backfill done: {backfilled} caption(s), "
                     f"{posters} poster(s) recovered")

        # ---- Phase B: feed walk for media posts the permalinks cannot fix ----
        # Both halves of the gap: posts with no media rows at all, and posts
        # whose rows had their file cleared by the integrity pass. Neither can
        # be reached by verify_source(), which only looks at existing rows.
        cand = conn.execute(
            """SELECT p.id, p.external_id, p.meta FROM posts p
               WHERE COALESCE(p.media_type, 'text') != 'text'
                 AND NOT EXISTS (SELECT 1 FROM media_files mf
                                 WHERE mf.post_id = p.id
                                   AND mf.local_path IS NOT NULL)"""
        ).fetchall()
        need = {}
        exhausted = 0
        for r in cand:
            try:
                m = json.loads(r["meta"] or "{}") or {}
            except Exception:
                m = {}
            if int(m.get("media_repair_attempts") or 0) >= FB_MEDIA_REPAIR_ATTEMPTS:
                exhausted += 1
                continue
            need[r["external_id"]] = r["id"]
        # Every post id we hold, so the walk can recognise a story it has no row
        # for at all. That is a different failure from missing media: a run
        # killed before it reached this post never wrote its row, so it is
        # invisible both to the media query above and to refresh (which only
        # looks at the newest posts). The walk has already paid to see it.
        known = {r["external_id"] for r in conn.execute(
            "SELECT external_id FROM posts")}
        if only:
            # the UI can target the posts it is showing, so a repair can be
            # scoped to a handful instead of the whole page
            wanted = {str(x).split(":", 1)[-1] for x in only}
            need = {k: v for k, v in need.items() if k in wanted}
        if not need:
            progress(100, "Media repair: nothing missing"
                     + (f" ({exhausted} gave up after "
                        f"{FB_MEDIA_REPAIR_ATTEMPTS} attempts)" if exhausted else ""))
            return {"source_id": source_id, "needed": 0, "repaired": 0,
                    "failed": 0, "still_missing": 0, "counts_refreshed": 0}

        total = len(need)
        progress(2, f"Media repair — {total} post(s) missing media; walking "
                 f"the feed to reach them…")
        fixed = failed = scanned = refreshed = holes = 0
        lock = threading.Lock()

        try:
            for st in g.feed_walk(page_url, page_id, cancel=cancel,
                                  max_posts=max_posts or 0):
                _check_cancel(cancel)
                pid = st.get("post_id") \
                    or FbGuest.decode_story_id(st.get("id") or "")
                if not pid:
                    continue
                scanned += 1
                if pid not in known:
                    # A hole: the archive has no row for this post at all, so
                    # neither media repair nor refresh would ever reach it.
                    # Store it media-only, deliberately. The row it writes is
                    # what makes the post visible to the refresh's comment
                    # sweep, which walks every stored post and sees 0 stored
                    # against Facebook's count — so the comments arrive on the
                    # next refresh without this run ever touching a comment
                    # endpoint. That matters: reply expansion is the one
                    # operation that has actually tripped a hard 1675004, and
                    # it is why media repair can run while nothing is waiting
                    # on a cooldown at all.
                    known.add(pid)
                    try:
                        self._guest_archive_post(source_id, st, page_url,
                                                 cancel=cancel, media_only=True,
                                                 activity=activity, item_name=pid)
                        with lock:
                            holes += 1
                        log.info("fb repair: stored hole %s (comments on the "
                                 "next refresh)", pid)
                    except JobCancelled:
                        raise
                    except Exception as e:
                        log.warning("fb repair hole %s failed: %s", pid, e)
                    continue
                if pid not in need:
                    if self._touch_post_counts(conn, f"fb:{pid}", st):
                        refreshed += 1
                    if scanned % 25 == 0:
                        progress(3 + 22.0 * min(1.0, scanned / 2000.0),
                                 f"Media repair: scanned {scanned} post(s), "
                                 f"{len(need)} still to fetch")
                    continue
                post_id = need.pop(pid)
                tile = f"m{pid}"
                if activity:
                    activity(tile, f"post {pid[-12:]}: media repair", item=tile)
                try:
                    self._guest_archive_post(source_id, st, page_url,
                                             cancel=cancel, media_only=True,
                                             activity=activity, item_name=pid)
                    # An archived post is not a repaired one: the media step
                    # swallows per-item download failures into placeholder
                    # rows, so ask the database whether a usable file actually
                    # landed rather than trusting that no exception escaped.
                    ok = conn.execute(
                        "SELECT COUNT(*) AS n FROM media_files "
                        "WHERE post_id = ? AND local_path IS NOT NULL",
                        (post_id,)).fetchone()["n"] > 0
                    with lock:
                        if ok:
                            fixed += 1
                        else:
                            failed += 1
                except WorkerSkipped:
                    with lock:
                        failed += 1
                except JobCancelled:
                    raise
                except Exception as e:
                    log.warning("fb media repair %s failed: %s", pid, e)
                    with lock:
                        failed += 1
                finally:
                    if activity:
                        activity(tile, None)
                progress(25 + 73.0 * (total - len(need)) / total,
                         f"Media repair {total - len(need)}/{total} post(s)"
                         + (f" — {failed} failed" if failed else ""))
                if not need:
                    break
        except FbError:
            # Throttled into uselessness: report what was done, do not pretend
            raise

        still = sorted(need)
        conn.execute("UPDATE sources SET last_refreshed = ? WHERE id = ?",
                     (_utcnow(), source_id))
        conn.commit()
        msg = f"Media repair — {fixed}/{total} post(s) recovered"
        if backfilled or posters:
            msg += f"; backfilled {backfilled} caption(s), {posters} poster(s)"
        if still:
            msg += f", {len(still)} not served by the feed"
        if failed:
            msg += f", {failed} failed"
        if refreshed:
            msg += f", {refreshed} live count(s) refreshed"
        if holes:
            msg += f", {holes} post(s) missing entirely were archived"
        if exhausted:
            msg += f", {exhausted} skipped (gave up earlier)"
        progress(100, msg)
        return {"source_id": source_id, "needed": total, "repaired": fixed,
                "failed": failed, "still_missing": len(still),
                "counts_refreshed": refreshed, "holes_filled": holes,
                "missing_posts": still[:50],
                "backfilled_captions": backfilled, "backfilled_posters": posters}

    def repair_media(self, source_id: str, progress: ProgressFn = NOOP,
                     activity: Optional[ActivityFn] = None,
                     cancel: IsCancelledFn = NO_CANCEL,
                     max_posts: int = 0, only=None) -> dict:
        """Re-fetch media for posts that have none (guest mode)."""
        conn = db.get_conn(self.data_dir, source_id)
        source = db.get_source(conn, source_id)
        if source is None or source["platform"] != "facebook":
            raise FbError("Source not found")
        if self.is_configured():
            raise FbError("Media repair is implemented for guest mode; this "
                          "page is using a token.")
        return self._guest_repair_media(source_id, progress,
                                        activity=activity, cancel=cancel,
                                        max_posts=max_posts, only=only)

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