"""Alternative logged-out surfaces, and a possible page-size lever.

Everything so far has used www.facebook.com's GraphQL, whose feed is capped at
3 posts/request. `kevinzg/facebook-scraper` (a long-lived, still-maintained
GitHub project) does not use GraphQL at all — it scrapes **mobile HTML**:

  * start URL   https://m.facebook.com/<account>/   (and FB_MBASIC_BASE_URL)
  * posts       article[data-ft*="top_level_post_id"]
  * `noscript=1` is set as a **cookie**, not the ?_fb_noscript=1 query param
    (which is what we tested before and which may well do nothing)
  * a Safari/macOS user-agent
  * pagination URLs contain `num_to_fetch=4`, and the library exposes a
    `posts_per_page` option that rewrites that number

Those are four things we have never tried. If m.facebook.com returns tens of
posts per HTML page, and/or honours `num_to_fetch`, the feed stops costing
~519 requests and the whole rate-limit framing changes.

Read-only GETs. Independent pacing (does not touch the archive's throttle
state); cooldown-aware so it cannot add to a trip the archive is parked on.
"""
import os
import re
import sys
import time

from curl_cffi import requests as creq

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FB_COOLDOWN, FB_THROTTLE  # noqa: E402

ACCOUNT = "pslatlanta"
HERE = os.path.dirname(os.path.abspath(__file__))

SAFARI_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 13_1) AppleWebKit/605.1.15"
             " (KHTML, like Gecko) Version/16.1 Safari/605.1.15")
ANDROID_UA = ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36"
              " (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")

# the library's own "for (;;);" prefixed JSON replies
POST_ATTR = re.compile(r'data-ft="[^"]*top_level_post_id[^"]*"')
ARTICLE = re.compile(r"<article\b", re.I)
NUM_TO_FETCH = re.compile(r"num_to_fetch=(\d+)")
CURSOR_RES = [
    re.compile(r'href[:=]"(/page_content[^"]+)"'),
    re.compile(r'href":"(\\/page_content[^"]+)"'),
    re.compile(r'href:"(/profile/timeline/stream/\?cursor[^"]+)"'),
]
LOGIN_WALLS = ("Log in to Facebook", 'name="email"', "loginfooter",
               "You must log in", "login_form")


def pace(seconds):
    time.sleep(seconds)


def fetch(url, ua=SAFARI_UA, noscript=False):
    s = creq.Session()
    cookies = {"noscript": "1"} if noscript else {}
    try:
        r = s.get(url, impersonate="safari", headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": ua,
            "Upgrade-Insecure-Requests": "1",
        }, cookies=cookies, timeout=40, allow_redirects=True)
        return r.status_code, r.text, r.url
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", url


def describe(label, url, **kw):
    status, body, final = fetch(url, **kw)
    if status is None:
        print(f"{label:44s} -> FETCH FAILED: {body[:90]}", flush=True)
        return None
    posts = len(POST_ATTR.findall(body))
    arts = len(ARTICLE.findall(body))
    wall = [w for w in LOGIN_WALLS if w in body]
    ntf = NUM_TO_FETCH.findall(body)
    print(f"{label:44s} -> HTTP {status} {len(body):>9,}B  "
          f"posts={posts:3d} article={arts:3d} "
          f"num_to_fetch={sorted(set(ntf))} "
          f"{'LOGINWALL:' + ','.join(wall[:2]) if wall else 'public'}",
          flush=True)
    if final != url:
        print(f"{'':44s}    redirected -> {final[:100]}", flush=True)
    for cr in CURSOR_RES:
        m = cr.search(body)
        if m:
            print(f"{'':44s}    cursor: {m.group(1)[:110]}", flush=True)
            return m.group(1)
    return None


def main():
    FB_THROTTLE.bind_state(os.path.join(HERE, "data", "fb_state.json"))
    wait = FB_COOLDOWN.until_wall() - time.time()
    if wait > 0:
        print(f"www cooldown active ({wait:.0f}s) — aborting to be safe",
              flush=True)
        return

    print("== 1. which hosts serve the page at all? (logged out) ==\n",
          flush=True)
    cursor = None
    for label, url, kw in (
        ("m.facebook.com  (Safari UA)", f"https://m.facebook.com/{ACCOUNT}/", {}),
        ("m.facebook.com  +noscript cookie",
         f"https://m.facebook.com/{ACCOUNT}/", {"noscript": True}),
        ("mbasic.facebook.com (Safari UA)",
         f"https://mbasic.facebook.com/{ACCOUNT}/", {}),
        ("mbasic.facebook.com +noscript cookie",
         f"https://mbasic.facebook.com/{ACCOUNT}/", {"noscript": True}),
        ("mbasic + Android UA",
         f"https://mbasic.facebook.com/{ACCOUNT}/", {"ua": ANDROID_UA}),
        ("free.facebook.com (zero-rating)",
         f"https://free.facebook.com/{ACCOUNT}/", {}),
    ):
        pace(5)
        got = describe(label, url, **kw)
        if got and not cursor:
            cursor = got
        if got:
            cursor = got
            print("", flush=True)

    print("\n== 2. is `num_to_fetch` a page-size lever? ==\n", flush=True)
    # Only meaningful if a cursor URL was found; otherwise try the documented
    # parameter directly on the timeline paths the library uses.
    candidates = []
    if cursor:
        base = "https://m.facebook.com" + cursor.replace("&amp;", "&")
        for n in (4, 50, 200):
            candidates.append((f"cursor num_to_fetch={n}",
                               re.sub(r"num_to_fetch=\d+", f"num_to_fetch={n}", base)))
    if not candidates:
        print("no cursor URL was found on any surface — cannot test "
              "num_to_fetch; that itself means these hosts are not usable",
              flush=True)
        return
    for label, url in candidates:
        pace(5)
        describe(label, url)


if __name__ == "__main__":
    main()
