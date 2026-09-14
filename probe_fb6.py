"""Probe 6: the page preloads ProfileCometTimelineFeedQuery — does its relay
blob carry the doc_id + variables + cursor we could replay anonymously?"""
from curl_cffi import requests as creq
import re, json

s = creq.Session(impersonate="chrome")
UA = {"Accept-Language": "en-US,en;q=0.9"}
r = s.get("https://www.facebook.com/pslatlanta/", timeout=30, headers=UA)
t = r.text

# find the preloader blocks
for m in re.finditer(r'"queryName":"ProfileCometTimelineFeedQuery"', t):
    seg = t[max(0, m.start() - 400): m.start() + 600]
    print("...", seg.replace("\n", " ")[:900])
    print("===")

# any doc_id near them?
i = t.find("ProfileCometTimelineFeedQuery")
if i > 0:
    window = t[max(0, i-2000): i+8000]
    docs = set(re.findall(r'(\d{15,22})', window))
    print("numeric ids near preloader:", sorted(docs)[:10])
