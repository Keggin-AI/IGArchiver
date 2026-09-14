"""Probe 3: the /about tab surprisingly carried 10 post ids (probably 'Life
events' or similar). Check the data shape there, and look for a real posts
listing with cursor pagination anywhere anonymous."""
from curl_cffi import requests as creq
import re

s = creq.Session(impersonate="chrome")
UA = {"Accept-Language": "en-US,en;q=0.9"}

r = s.get("https://www.facebook.com/pslatlanta/about/", timeout=30, headers=UA)
t = r.text.replace('\\"', '"')
ids = set(re.findall(r'top_level_post_id"?\s*:\s*"?(\d{10,})', t))
print("about ids:", len(ids))

for pid in list(ids)[:3]:
    i = t.find(pid)
    seg = t[max(0, i-500): i+2500]
    msg = re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.){10,300})"', seg)
    tm = re.search(r'"publish_time"\s*:\s*(\d+)', seg)
    cc = re.search(r'"comment_count"\s*:\s*\{[^}]*"count"\s*:\s*(\d+)', seg)
    print(f"-- {pid}: time={tm.group(1) if tm else '?'} comments={cc.group(1) if cc else '?'}")
    if msg:
        print("   ", msg.group(1)[:120])

# Any GraphQL cursor for posts on www? Search for "PrimNavCurser" style or feed cursors
for marker in ['"feed_cursor', '"cursor":', 'StoriesSearchContainer', 'ProfilePostsFeed',
               'page_timeline', 'timeline_feed']:
    print(marker, ":", t.count(marker))

# Graph explorer without login? no. Public page RSS? long dead. Try PagePlugin feed data
r2 = s.get("https://www.facebook.com/pslatlanta/posts/", timeout=30, headers=UA)
t2 = r2.text.replace('\\"', '"')
ids2 = set(re.findall(r'top_level_post_id"?\s*:\s*"?(\d{10,})', t2))
print("posts tab ids:", len(ids2), list(ids2)[:5])
