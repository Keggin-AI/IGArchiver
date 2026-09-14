"""Do other Facebook surfaces serve more posts per request than the 3-post
desktop feed?

`/api/graphqlbatch/` is gone (404) and the feed's count variable is hard-capped
at 3, so probe the remaining surfaces for a fatter page:

  * mbasic.facebook.com   — the HTML/text client, historically ~10 posts/page
  * m.facebook.com        — the mobile web client
  * /<page>/posts/        — the SEO posts route (server-rendered)
  * the desktop profile HTML itself — how many posts does it preload for free?

Counted per response: distinct post permalinks / story ids / video ids, and
whether the response is a login wall instead of content.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_THROTTLE  # noqa: E402

SLUG = "pslatlanta"
DELAY = float(os.environ.get("FB_PROBE_DELAY", "4.0"))

SURFACES = [
    ("mbasic.facebook.com", f"https://mbasic.facebook.com/{SLUG}"),
    ("mbasic /posts", f"https://mbasic.facebook.com/{SLUG}/posts"),
    ("m.facebook.com", f"https://m.facebook.com/{SLUG}"),
    ("desktop /posts", f"https://www.facebook.com/{SLUG}/posts/"),
    ("desktop profile", f"https://www.facebook.com/{SLUG}/"),
]


def count_posts(html: str) -> dict:
    """Signals that a body carries real posts rather than a login wall."""
    return {
        "posts_links": len(set(re.findall(r"/posts/(?:pfbid)?([A-Za-z0-9]+)", html))),
        "story_fbid": len(set(re.findall(r"story_fbid=(\d+)", html))),
        "pfbid": len(set(re.findall(r"pfbid([A-Za-z0-9]+)", html))),
        "uzpf_ids": len(set(re.findall(r'"Uzpf[A-Za-z0-9_\-]+"', html))),
        "permalink_url": len(set(re.findall(r'"permalink_url":"([^"]+)"', html))),
        "login_words": len(re.findall(r"log in|Log In|password", html, re.I)),
    }


def main():
    FB_THROTTLE.set_delay(DELAY)
    g = FbGuest()
    print(f"probing surfaces for @{SLUG} — pacing {DELAY}s\n")
    for label, url in SURFACES:
        try:
            FB_THROTTLE.wait()
            r = g._s.get(url, headers={
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
                "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none", "Upgrade-Insecure-Requests": "1",
            }, timeout=45, allow_redirects=True)
        except Exception as e:
            print(f"{label:20s} -> transport error: {e}")
            continue
        body = r.text or ""
        c = count_posts(body)
        print(f"{label:20s} -> HTTP {r.status_code}  {len(body):>7} bytes  "
              f"final={r.url[:52]}")
        print(f"{'':20s}    posts_links={c['posts_links']:>4} "
              f"story_fbid={c['story_fbid']:>4} pfbid={c['pfbid']:>4} "
              f"uzpf={c['uzpf_ids']:>4} permalink_url={c['permalink_url']:>4} "
              f"loginish={c['login_words']:>4}")


if __name__ == "__main__":
    main()
