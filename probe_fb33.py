"""Probe 33: classify the 43 'text' posts by fetching their permalink HTML
and scanning for attachment markers (link styling / event / share)."""
import sys, re, json, time
sys.path.insert(0, '.')
from archivr import db
from archivr.fb import FbGuest

g = FbGuest()
PAGE = "https://www.facebook.com/pslatlanta/"
g._warm(PAGE)
conn = db.get_conn('data', 'fb:100069189880405')

rows = conn.execute(
    "SELECT id, permalink FROM posts WHERE media_type='text' "
    "AND source_id LIKE 'fb:%' AND id NOT LIKE 'fb:_I%' LIMIT 10").fetchall()
print(f"{len(rows)} text posts to classify\n")

MARKERS = ['"styling"', '"Event"', '"external_url"', '"link_url"',
           '"attached_story"', 'preferred_thumbnail', '"event_"',
           '"date_time"', '"place_"', '"sales_event"']

for r in rows:
    pid, perm = r["id"], r["permalink"]
    try:
        resp = g._s.get(perm, timeout=30)
        h = resp.text
    except Exception as e:
        print(f"{pid}: FETCH FAIL {e}")
        continue
    found = {m: h.count(m) for m in MARKERS if m in h}
    # og tags for this post
    og = {}
    for prop in ("og:title", "og:description", "og:image", "og:url"):
        m = re.search(r'<meta property="%s" content="([^"]*)"' % prop, h)
        if m:
            og[prop] = m.group(1)[:90]
    print(f"== {pid}  ({resp.status_code}, {len(h)} B)")
    print("   markers:", found)
    for k, v in og.items():
        print(f"   {k}: {v}")
    time.sleep(2.0)
