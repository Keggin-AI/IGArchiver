"""Probe 2: can an anonymous client paginate a FB page's posts at all?
Try: sk=events? about? videos tab? and check a post permalink page anonymously."""
from curl_cffi import requests as creq
import re

s = creq.Session(impersonate="chrome")
UA = {"Accept-Language": "en-US,en;q=0.9"}

# 1. Permalink of a known post
r = s.get("https://www.facebook.com/pslatlanta/posts/1404807145168935", timeout=30, headers=UA)
t = r.text
print("permalink:", r.status_code, len(t))
seg = t.replace('\\"', '"')
msgs = re.findall(r'"message"\s*:\s*"((?:[^"\\]|\\.){10,600})"', seg)
print("  messages:", len(msgs))
for m in msgs[:2]:
    print("  ", m[:130])
cc = re.findall(r'"comment_count"\s*:\s*\{[^}]*"count"\s*:\s*(\d+)', seg)
rc = re.findall(r'"reaction_count"\s*:\s*\{[^}]*"count"\s*:\s*(\d+)', seg)
print("  comment_count:", cc[:3], "reaction_count:", rc[:3])
imgs = re.findall(r'"image"\s*:\s*\{\s*"uri"\s*:\s*"(https[^"]{20,200})"', seg)
print("  image urls:", len(imgs), imgs[:1])

# 2. Tab pages: videos / about / notes
for tab in ["videos", "about", "reviews"]:
    r2 = s.get(f"https://www.facebook.com/pslatlanta/{tab}/", timeout=30, headers=UA)
    ids = set(re.findall(r'top_level_post_id\\"?\s*:\s*\\"(\d{10,})', r2.text))
    print(f"{tab}:", r2.status_code, len(r2.text), "ids:", len(ids), list(ids)[:3])

# 3. Pagination: does the page offer a "see more" cursor link?
r3 = s.get("https://www.facebook.com/pslatlanta/", timeout=30, headers=UA)
cursors = re.findall(r'(?:cursor|after)\\"?\s*:\s*\\"([A-Za-z0-9_\-]{15,})', r3.text)
print("cursors on page:", len(cursors), cursors[:2])
