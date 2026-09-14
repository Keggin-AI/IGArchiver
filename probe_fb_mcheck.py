"""Is the `top_level_post_id` hit on m.facebook.com real post data or JS noise?

The surface audit counted 2 occurrences of `top_level_post_id` in the response
to m.facebook.com/pslatlanta/ -- but that response had already 302'd to
www.facebook.com/pslatlanta/?_rdr, and the www profile page is a JS shell.
One request, printing the surrounding context so this is settled by looking
rather than by guessing.
"""
import os
import re
import sys

from curl_cffi import requests as creq

PLAY = "https://m.facebook.com/pslatlanta/"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 13_1) AppleWebKit/605.1.15"
      " (KHTML, like Gecko) Version/16.1 Safari/605.1.15")

FT_PAT = re.compile(r'data-ft="[^"]*top_level_post_id')
LINK_PAT = re.compile(r'href="[^"]*/posts/\d+')


def main():
    s = creq.Session()
    r = s.get(PLAY, impersonate="chrome", headers={
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9", "User-Agent": UA,
    }, timeout=40)
    html = r.text
    print("HTTP %s  %s bytes" % (r.status_code, format(len(html), ",")))
    print("final url: %s\n" % r.url)

    print("<article> count             : %d" % len(re.findall(r"<article", html, re.I)))
    print("data-ft=...top_level_post_id: %d" % len(FT_PAT.findall(html)))
    print("bare top_level_post_id      : %d" % len(re.findall("top_level_post_id", html)))
    print("permalink anchors           : %d" % len(LINK_PAT.findall(html)))

    print("\n-- context around each bare occurrence --")
    for m in re.finditer("top_level_post_id", html):
        a = max(0, m.start() - 110)
        b = min(len(html), m.end() + 60)
        print("  ...%r" % html[a:b])

    print("\n-- is this the www JS shell? --")
    for marker in ('"LSD",[]', "require(", "bigPipe", "initialCookieConsent"):
        print("  %-24s %s" % (marker, "yes" if marker in html else "no"))


if __name__ == "__main__":
    main()
