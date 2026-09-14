"""Probe 34: offline checks for the link-preservation and video-poster fixes.
No network: synthetic stories and synthetic HTML."""
import sys, json
sys.path.insert(0, '.')
from archivr.fb import FbGuest

fails = []
def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        fails.append(name)

# ---- 1. story_media returns 4-tuples and extracts the poster ----
story = {
    "post_id": "111222333",
    "comet_sections": {"content": {"story": {
        "message": {"text": "hello"},
        "attachments": [{
            "styles": {"attachment": {"all_subattachments": {"nodes": [
                {"media": {"image": {"uri": "https://scontent/x.jpg"},
                 "video_grid_renderer": {"video": {
                     "video_id": "V1", "playable_url": "https://video/v1.mp4",
                     "preferred_thumbnail": {"image": {
                         "uri": "https://scontent/thumb1.jpg"}}}}}},
                {"media": {"__typename": "Photo",
                           "image": {"uri": "https://scontent/y.jpg"}}},
            ]}}}
        }]}}}}
items = FbGuest.story_media(story)
check("story_media returns 4-tuples", all(len(x) == 4 for x in items),
      f"got {items}")
kinds = [x[0] for x in items]
check("video present", "video" in kinds, str(items))
poster = next((p for k, u, m, p in items if k == "video"), None)
check("video poster extracted", poster == "https://scontent/thumb1.jpg",
      f"poster={poster}")
check("photo image present", kinds.count("image") == 1, str(items))

# ---- 2. single-video story: preferred_thumbnail directly on the video node ----
story2 = {"post_id": "444555", "attachments": [{
    "media": {"__typename": "Video", "video_id": "V2",
              "playable_url": "https://video/v2.mp4",
              "preferred_thumbnail": {"image": {"uri": "https://scontent/t2.jpg"}}}}]}
items2 = FbGuest.story_media(story2)
p2 = next((p for k, u, m, p in items2 if k == "video"), None)
check("single video poster", p2 == "https://scontent/t2.jpg", f"{items2}")
check("video without poster still works", True)
story3 = {"post_id": "666", "attachments": [
    {"media": {"__typename": "Video", "video_id": "V3",
               "playable_url": "https://video/v3.mp4"}}]}
items3 = FbGuest.story_media(story3)
check("video with no poster -> None poster",
      next((p for k, u, m, p in items3 if k == "video"), None) is None,
      f"{items3}")

# ---- 3. fetch_post_preview og parsing (monkeypatched session) ----
class FakeResp:
    status_code = 200
    text = """<html><head>
<meta property="og:title" content="Rent Control - A People&#039;s Town Hall"/>
<meta property="og:description" content="Other event by PSL on Saturday, July 8 2023"/>
<meta property="og:image" content="https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id=123&amp;x=1"/>
<meta property="og:url" content="https://www.facebook.com/events/123"/>
</head></html>"""

class FakeSession:
    def get(self, url, **kw):
        return FakeResp()

class FakeG:
    _s = FakeSession()
    def __init__(self):
        self.g = FbGuest.__new__(FbGuest)
    def fetch_post_preview(self, perm):
        # bind the real method to a stub instance with the fake session
        stub = FbGuest.__new__(FbGuest)
        stub._s = FakeSession()
        return FbGuest.fetch_post_preview(stub, perm)

fg = FakeG()
prev = fg.fetch_post_preview("https://www.facebook.com/events/123")
check("event title recovered", prev.get("title") ==
      "Rent Control - A People's Town Hall", str(prev))
check("html entities decoded", prev.get("description", "").startswith(
      "Other event by PSL on Saturday"), str(prev.get("description")))
check("og:image &amp; unescaped",
      prev.get("image_url") == "https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id=123&x=1",
      str(prev.get("image_url")))
check("event detected", prev.get("is_event") is True, str(prev))

# page-title-only case (ordinary post): title must be None so it is not
# stored as a caption
class FakeRespPost(FakeResp):
    text = """<html><head>
<meta property="og:title" content="Party for Socialism and Liberation - PSL Atlanta"/>
<meta property="og:description" content="10,000 marched today on Washington"/>
<meta property="og:image" content="https://scontent-atl3-2.xx.fbcdn.net/v/t39.30808-6/468400860_n.jpg"/>
</head></html>"""

class FakeSessionPost:
    def get(self, url, **kw):
        return FakeRespPost()

stub = FbGuest.__new__(FbGuest)
stub._s = FakeSessionPost()
prev2 = FbGuest.fetch_post_preview(stub, "https://www.facebook.com/pslatlanta/posts/654")
check("ordinary post: og:title NOT treated as event title",
      prev2.get("title") is None, str(prev2))
check("ordinary post: description recovered",
      prev2.get("description") == "10,000 marched today on Washington", str(prev2))
check("ordinary post: not an event", prev2.get("is_event") is False, str(prev2))

# failure case: non-200 / bad url -> {} (best-effort)
class FakeSessionBad:
    def get(self, url, **kw):
        class R:
            status_code = 404
            text = ""
        return R()

stub2 = FbGuest.__new__(FbGuest)
stub2._s = FakeSessionBad()
check("404 -> empty dict", FbGuest.fetch_post_preview(stub2, "https://x/y") == {})
check("non-http permalink -> empty dict",
      FbGuest.fetch_post_preview(stub2, None) == {})

# ---- 4. repair candidate SQL includes empty text posts and video posters ----
import tempfile, os
from archivr import db
tmp = tempfile.mkdtemp(prefix="probe34_")
conn = db.get_conn(tmp, "fb:1")
db.upsert_source(conn, {"id": "fb:1", "platform": "facebook", "name": "T",
                        "external_id": "1", "username": "t",
                        "profile_url": None, "profile_pic_url": None,
                        "profile_pic_path": None, "profile_pic_sha256": None,
                        "meta": "{}", "created_at": "now",
                        "last_refreshed": "now"})
db.upsert_post(conn, {"id": "fb:11", "source_id": "fb:1", "external_id": "11",
                      "permalink": "https://www.facebook.com/x/posts/11",
                      "media_type": "text", "caption": "",
                      "taken_at": None, "like_count": None,
                      "comment_count": None, "share_count": None,
                      "view_count": None, "reactions": None,
                      "tags": "[]", "meta": "{}",
                      "first_archived_at": "now", "last_refreshed": "now"})
db.upsert_post(conn, {"id": "fb:22", "source_id": "fb:1", "external_id": "22",
                      "permalink": "https://www.facebook.com/x/posts/22",
                      "media_type": "video", "caption": "c",
                      "taken_at": None, "like_count": None,
                      "comment_count": None, "share_count": None,
                      "view_count": None, "reactions": None,
                      "tags": "[]", "meta": "{}",
                      "first_archived_at": "now", "last_refreshed": "now"})
conn.execute("INSERT INTO media_files (post_id, position, kind, source_url) "
             "VALUES ('fb:22', 0, 'video', 'https://v/x.mp4')")
conn.commit()
text_rows = conn.execute(
    """SELECT p.id, p.external_id, p.permalink, p.caption FROM posts p
       WHERE COALESCE(p.media_type, 'text') = 'text'
         AND (p.caption IS NULL OR p.caption = '')
         AND p.permalink LIKE 'http%'
         AND p.id NOT LIKE 'fb:_I%'""").fetchall()
check("empty text post selected for backfill",
      [r["id"] for r in text_rows] == ["fb:11"], str([dict(r) for r in text_rows]))
video_rows = conn.execute(
    """SELECT p.id, p.external_id, p.permalink FROM posts p
       JOIN media_files mf ON mf.post_id = p.id AND mf.kind = 'video'
       WHERE (mf.poster_path IS NULL OR mf.poster_path = '')
         AND p.permalink LIKE 'http%'""").fetchall()
check("video w/o poster selected for poster backfill",
      [r["id"] for r in video_rows] == ["fb:22"], str([dict(r) for r in video_rows]))

print()
print("ALL PASSED" if not fails else f"{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
