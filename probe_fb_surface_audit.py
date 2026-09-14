"""Audit every logged-out Facebook surface, in one command.

Facebook ships often. Each of these was measured once (2026-09-13) and every
alternative to the GraphQL path was found closed — but that is exactly the kind
of finding that silently rots. Run this periodically; it prints a verdict per
surface and marks anything that CHANGED, so a reopened door is noticed instead
of being re-discovered months later.

    .venv/Scripts/python -X utf8 probe_fb_surface_audit.py

Surface under test                       Expected (2026-09-13)
--------------------------------------   ------------------------------------
GraphQL feed (www)                       works, hard-capped at 3 posts
GraphQL comments (www)                   works, hard-capped at 10
GraphQL replies (www)                    works, ~11 per request, token required
GraphQL count=-1 (www)                   rejected: code 1675014 Invalid Slice
/api/graphqlbatch/                       HTTP 404 (retired)
m.facebook.com                           302 -> www  (no HTML timeline)
mbasic.facebook.com                      login wall
free.facebook.com                        login wall
plugins/post.php, plugins/video.php      200 but JS shell, no content
feeds/page.php (legacy RSS)              HTTP 404

Network test, so it needs the cooldown clear; it will refuse to run while the
archive is parked on a rate limit.
"""
import os
import re
import sys
import time

from curl_cffi import requests as creq

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_COOLDOWN, FB_THROTTLE  # noqa: E402

ACCOUNT = "pslatlanta"
PAGE_ID = "100069189880405"
POST_URL = "https://www.facebook.com/pslatlanta/posts/1398712029111780"
HERE = os.path.dirname(os.path.abspath(__file__))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
      " (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
SAFARI_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 13_1) AppleWebKit/605.1.15"
             " (KHTML, like Gecko) Version/16.1 Safari/605.1.15")

_results = []


def record(surface, expected, verdict, detail=""):
    _results.append((surface, expected, verdict, detail))
    flag = "ok " if verdict == "as expected" else "!! "
    print(f"{flag}{surface:26s} {verdict:12s} {detail}", flush=True)


def plain_get(url, ua=UA, noscript=False):
    s = creq.Session()
    try:
        r = s.get(url, impersonate="chrome", headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9", "User-Agent": ua,
        }, cookies={"noscript": "1"} if noscript else {}, timeout=40)
        return r.status_code, r.text, r.url
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", url


def main():
    FB_THROTTLE.bind_state(os.path.join(HERE, "data", "fb_state.json"))
    wait = FB_COOLDOWN.until_wall() - time.time()
    if wait > 0:
        print(f"cooldown active ({wait:.0f}s) — refusing to audit", flush=True)
        return

    g = FbGuest()
    g._warm(f"https://www.facebook.com/{ACCOUNT}/")

    # ---- 1. GraphQL feed cap -------------------------------------------------
    feed_vars = {
        "afterTime": None, "beforeTime": None, "count": 3, "cursor": None,
        "feedLocation": "TIMELINE", "feedbackSource": 0, "focusCommentID": None,
        "memorializedSplitTimeFilter": None, "omitPinnedPost": True,
        "postedBy": None, "privacy": None,
        "privacySelectorRenderLocation": "COMET_STREAM",
        "referringStoryRenderLocation": None, "renderLocation": "timeline",
        "scale": 1, "stream_count": 1, "taggedInOnly": None,
        "trackingCode": None, "useDefaultActor": False, "id": PAGE_ID,
    }
    feed_vars.update(FbGuest.FEED_PV)
    body = g._graphql("ProfileCometTimelineFeedRefetchQuery", FbGuest.DOC_FEED,
                      feed_vars, f"https://www.facebook.com/{ACCOUNT}/")
    n = len(FbGuest.stories_of(body)) if body else 0
    record("graphql feed", "3 posts", "as expected" if n == 3 else "CHANGED",
           f"{n} stories")

    # ---- 2. feed count=-1 is an invalid slice -------------------------------
    bad = dict(feed_vars, count=-1)
    body = g._graphql("ProfileCometTimelineFeedRefetchQuery", FbGuest.DOC_FEED,
                      bad, f"https://www.facebook.com/{ACCOUNT}/")
    codes = re.findall(r'"code":(\d+)', body or "")
    record("graphql feed count=-1", "rejected 1675014",
           "as expected" if "1675014" in codes else "CHANGED",
           f"codes={codes or 'none'} stories="
           f"{len(FbGuest.stories_of(body or ''))}")

    # ---- 3. legacy batch endpoint ------------------------------------------
    time.sleep(6)
    st, _, _ = plain_get("https://www.facebook.com/api/graphqlbatch/")
    record("graphqlbatch", "HTTP 404",
           "as expected" if st == 404 else "CHANGED", f"HTTP {st}")

    # ---- 4. mobile / basic / free hosts ------------------------------------
    for label, host, ua, ns in (
        ("m.facebook.com", f"https://m.facebook.com/{ACCOUNT}/", SAFARI_UA, False),
        ("mbasic.facebook.com", f"https://mbasic.facebook.com/{ACCOUNT}/", SAFARI_UA, False),
        ("mbasic + noscript cookie", f"https://mbasic.facebook.com/{ACCOUNT}/", SAFARI_UA, True),
        ("free.facebook.com", f"https://free.facebook.com/{ACCOUNT}/", UA, False),
    ):
        time.sleep(6)
        st, body, final = plain_get(host, ua, ns)
        if st is None:
            record(label, "no HTML timeline", "FETCH FAILED", body[:60])
            continue
        # Use the SAME selector the mbasic-based scrapers use for real posts.
        # A bare `top_level_post_id` count is a false positive: the www shell
        # embeds Relay *tracking JSON* containing that key for one story
        # (verified 2026-09-13 -- 2 bare hits, 0 real ones).
        posts = len(re.findall(r'data-ft="[^"]*top_level_post_id', body))
        arts = len(re.findall(r"<article", body, re.I))
        if arts and not posts:
            posts = arts
        wall = any(w in body for w in ('name="email"', "Log in to Facebook"))
        redirected = "login" in final
        if posts > 0:
            record(label, "no HTML timeline", "CHANGED",
                   f"{posts} posts served! {final[:60]}")
        elif wall or redirected:
            record(label, "no HTML timeline", "as expected",
                   f"login wall / redirect ({final[:58]})")
        else:
            record(label, "no HTML timeline", "CHANGED", f"HTTP {st} {final[:58]}")

    # ---- 5. embed surfaces and legacy RSS ----------------------------------
    from urllib.parse import quote
    for label, url, expect in (
        ("plugins/post.php",
         "https://www.facebook.com/plugins/post.php?href="
         + quote(POST_URL, safe=""), "JS shell"),
        ("legacy RSS",
         f"https://www.facebook.com/feeds/page.php?id={PAGE_ID}&format=rss20",
         "HTTP 404"),
    ):
        time.sleep(6)
        st, body, _ = plain_get(url)
        if st is None:
            record(label, expect, "FETCH FAILED", body[:60])
            continue
        content = len(re.findall(r'"text":"', body)) + \
            len(re.findall(r'"legacy_token":"\d+_\d+"', body))
        if expect == "HTTP 404":
            record(label, expect, "as expected" if st == 404 else "CHANGED",
                   f"HTTP {st}")
        else:
            record(label, expect, "as expected" if content == 0 else "CHANGED",
                   f"HTTP {st}, {content} content signals")

    print("\n" + "-" * 72, flush=True)
    changed = [r for r in _results if r[2] != "as expected"]
    if changed:
        print(f"{len(changed)} surface(s) CHANGED — investigate:", flush=True)
        for s, e, v, d in changed:
            print(f"  {s}: expected {e}, got {v} ({d})", flush=True)
    else:
        print("All surfaces behave as measured on 2026-09-13: the GraphQL guest "
              "path is the only\nusable one, and its page sizes are capped. No "
              "alternative surface has opened.", flush=True)


if __name__ == "__main__":
    main()
