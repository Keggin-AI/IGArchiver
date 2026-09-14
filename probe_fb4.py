"""Probe 4: cursor-shaped values on the page — do they enable anonymous pagination?"""
from curl_cffi import requests as creq
import re

s = creq.Session(impersonate="chrome")
UA = {"Accept-Language": "en-US,en;q=0.9"}

r = s.get("https://www.facebook.com/pslatlanta/about/", timeout=30, headers=UA)
t = r.text.replace('\\"', '"')
ctxs = set(re.findall(r'"cursor":\s*"([A-Za-z0-9_\-+=/]{10,})"', t))
print("distinct cursor-ish values:", len(ctxs))
for c in list(ctxs)[:5]:
    print("  ", c[:60], "len", len(c))

# Also check for "after_cursor" / page_info style
for m in re.finditer(r'([\w_]*cursor[\w_]*)\s*:\s*"([A-Za-z0-9_\-+=/]{8,})"', t):
    print("field:", m.group(1), "->", m.group(2)[:50])

# Any link with sk= or ?id= that looks like "see more posts"?
mores = re.findall(r'href="(/pslatlanta/[^"]*)"', t)
from collections import Counter
print(Counter(mores).most_common(12))
