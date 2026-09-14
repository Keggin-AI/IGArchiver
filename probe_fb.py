"""Probe: what post data does an anonymous www.facebook.com page carry?"""
from curl_cffi import requests as creq
import re

s = creq.Session(impersonate="chrome")
r = s.get("https://www.facebook.com/pslatlanta/", timeout=30,
          headers={"Accept-Language": "en-US,en;q=0.9"})
t = r.text
print("page size:", len(t))

# All post ids across the whole page
ids = set(re.findall(r'top_level_post_id\\"?\s*:\s*\\"(\d{10,})', t))
ids |= set(re.findall(r'story_fbid\\"\]\s*:\s*\[\\"(\d{10,})', t))
print("distinct post ids:", len(ids), list(ids)[:5])

# Unescape a window around the first story and mine post fields
i = t.find("story_fbid")
seg = t[max(0, i - 3000): i + 6000].replace('\\"', '"')

for m in re.finditer(r'"message"\s*:\s*"((?:[^"\\]|\\.){10,400})"', seg):
    print("MSG:", m.group(1)[:140])
for m in re.finditer(r'"publish_time"\s*:\s*(\d+)', seg):
    print("TIME:", m.group(1))
for m in re.finditer(r'"comment_count"\s*:\s*\{[^}]*"count"\s*:\s*(\d+)', seg):
    print("COMMENTS:", m.group(1))
for m in re.finditer(r'"reaction_count"\s*:\s*\{[^}]*"count"\s*:\s*(\d+)', seg):
    print("REACTIONS:", m.group(1))
for m in re.finditer(r'"image"\s*:\s*\{\s*"uri"\s*:\s*"([^"]{20,160})"', seg):
    print("IMG:", m.group(1)[:120])
