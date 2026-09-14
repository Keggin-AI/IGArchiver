"""Probe 35: live validation of fetch_post_preview on the real archive —
2 empty text posts + 2 video posts. No DB writes: just show what would be stored."""
import sys, json
sys.path.insert(0, '.')
from archivr import db
from archivr.fb import FbGuest

conn = db.get_conn('data', 'fb:100069189880405')
g = FbGuest()
PAGE = "https://www.facebook.com/pslatlanta/"
g._warm(PAGE)

text_rows = conn.execute(
    """SELECT id, permalink FROM posts
       WHERE media_type='text' AND (caption IS NULL OR caption='')
         AND permalink LIKE 'http%' AND id NOT LIKE 'fb:_I%' LIMIT 2""").fetchall()
video_rows = conn.execute(
    """SELECT p.id, p.permalink FROM posts p
       JOIN media_files mf ON mf.post_id = p.id AND mf.kind='video'
       WHERE (mf.poster_path IS NULL OR mf.poster_path='') LIMIT 2""").fetchall()

for label, rows in (("TEXT/LINK", text_rows), ("VIDEO", video_rows)):
    for r in rows:
        prev = g.fetch_post_preview(r["permalink"])
        print(f"== {label} {r['id']}")
        print(f"   title:  {prev.get('title')}")
        print(f"   desc:   {(prev.get('description') or '')[:120]}")
        print(f"   image:  {(prev.get('image_url') or '')[:100]}")
        print(f"   event:  {prev.get('is_event')}")
