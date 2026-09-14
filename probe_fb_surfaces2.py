"""Close the last two cheap doors: plugin embeds and the legacy RSS feed.

Both are surfaces Facebook built *specifically for logged-out consumption*,
so if either still works it is a per-request win that does not touch the
GraphQL rate limiter at all:

  * https://www.facebook.com/plugins/post.php?href=<post url>
    -> server-rendered HTML for embedding a public post
  * https://www.facebook.com/plugins/video.php?href=<reel url>
    -> same, for a video/reel
  * https://www.facebook.com/feeds/page.php?id=<page id>&format=rss20
    -> the legacy page feed. Reported dead since ~2015; confirming so it can
       be ruled out permanently rather than re-tested every few months.

Read-only GETs, plain www host, 4 requests, cooldown-guarded.
"""
import os
import re
import sys
import time
from urllib.parse import quote

from curl_cffi import requests as creq

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FB_COOLDOWN, FB_THROTTLE  # noqa: E402

PAGE_ID = "100069189880405"
POST_URL = "https://www.facebook.com/pslatlanta/posts/1398712029111780"
REEL_URL = "https://www.facebook.com/reel/2489517154876738/"
HERE = os.path.dirname(os.path.abspath(__file__))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
      " (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")


def fetch(url):
    s = creq.Session()
    try:
        r = s.get(url, impersonate="chrome", headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": UA,
        }, timeout=40, allow_redirects=True)
        return r.status_code, r.text, r.url
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", url


def report(label, url):
    status, body, final = fetch(url)
    if status is None:
        print(f"{label:34s} -> FETCH FAILED {body[:80]}", flush=True)
        return
    # signals that the payload actually contains post/comment content
    texts = len(re.findall(r'"text":"', body))
    comment_ids = len(re.findall(r'"Y29tbWVudDox', body))
    legacy = len(re.findall(r'"legacy_token":"\d+_\d+"', body))
    rss_items = len(re.findall(r"<item>", body))
    print(f"{label:34s} -> HTTP {status} {len(body):>9,}B  "
          f"rss_items={rss_items} texts={texts} "
          f"b64comments={comment_ids} legacy_tokens={legacy}", flush=True)
    if final != url:
        print(f"{'':34s}    -> {final[:110]}", flush=True)
    low = body.lower()
    for w in ("log in to continue", "you must log in", 'name="email"'):
        if w in low:
            print(f"{'':34s}    LOGIN WALL ({w})", flush=True)
            break


def main():
    FB_THROTTLE.bind_state(os.path.join(HERE, "data", "fb_state.json"))
    if FB_COOLDOWN.until_wall() - time.time() > 0:
        print("cooldown active — aborting", flush=True)
        return
    for label, url in (
        ("plugins/post.php (public post)", "https://www.facebook.com/plugins/post.php"
         f"?href={quote(POST_URL, safe='')}&show_text=true&width=500"),
        ("plugins/video.php (reel)", "https://www.facebook.com/plugins/video.php"
         f"?href={quote(REEL_URL, safe='')}&show_text=true&width=500"),
        ("legacy RSS rss20", "https://www.facebook.com/feeds/page.php"
         f"?id={PAGE_ID}&format=rss20"),
        ("plugins/page.php (page embed)", "https://www.facebook.com/plugins/page.php"
         f"?href={quote('https://www.facebook.com/pslatlanta/', safe='')}&width=500"),
    ):
        time.sleep(5)
        report(label, url)


if __name__ == "__main__":
    main()
