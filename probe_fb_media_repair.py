"""Offline checks for Facebook media repair. No network.

The bug this covers: 1,290 of a 1,555-post archive had no media at all while
every refresh reported success, because `_guest_archive_post` — the only code
that downloads media — is only ever handed the newest posts the feed walk
returns, and `integrity.verify_source` can only inspect rows that already
exist. A post with no rows is invisible to both, so it was unreachable.

Each case gets its own fixture: repair mutates the database, so sharing one
made later cases silently no-op (which is exactly how this suite first caught
a real bug and two bad tests).

Covers
  1. candidate selection: no rows AND cleared rows; not text; not held
  2. repair produces media rows (real story parsers, stubbed download)
  3. the comment walk is suppressed (this is media work only)
  4. posts passed on the way get their live counts refreshed
  5. a download yielding no usable file is failed, not repaired
  6. the give-up ceiling stops re-requesting it forever
  7. posts the feed never serves are reported, not silently dropped
  8. `only` scoping and `max_posts` bounding
  9. nothing missing -> an honest no-op
 10. the root cause, reproduced: a cancelled run writes the post row and
     then dies at the media checkpoint, leaving it typed but medialess —
     and repair then heals exactly that post
"""
import base64
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from archivr import db, fb  # noqa: E402

SOURCE_ID = "fb:100069189880405"
PAGE_URL = "https://www.facebook.com/pslatlanta/"
ALL = ("1001", "1002", "1003", "1004", "1005", "1006")

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


def calm():
    fb.FB_COOLDOWN._until = 0.0
    fb.FB_COOLDOWN._escalation = 0
    fb.FB_COOLDOWN._trips = 0
    fb.FB_COOLDOWN._clean = 0
    fb.FB_THROTTLE.set_bounds(fast=0.001, slow=0.05)
    fb.FB_THROTTLE.set_delay(0.001)


def story(pid, media=("video",), counts=(7, 3, 2)):
    """A feed story shaped the way FbGuest.story_media/story_counts read it."""
    atts = []
    for kind in media:
        if kind == "video":
            atts.append({"media": {"__typename": "Video", "id": f"v{pid}",
                                   "playable_url": f"https://video.xx.fbcdn.net/{pid}.mp4"}})
        else:
            atts.append({"media": {"__typename": "Photo", "id": f"p{pid}",
                                   "viewer_image": {"uri": f"https://scontent.xx.fbcdn.net/{pid}.jpg"}}})
    likes, comments, shares = counts
    return {
        "post_id": pid,
        "creation_time": 1700000000,
        "feedback": {"id": base64.b64encode(f"feedback:{pid}".encode()).decode()},
        "comet_sections": {
            "content": {"story": {
                "message": {"text": f"post {pid}"},
                "wwwURL": f"https://www.facebook.com/{pid}",
                "attachments": atts,
            }},
            "feedback": {"story": {"story_ufi_container": {"story": {
                "feedback_context": {"feedback_target_with_context": {
                    "comet_ufi_summary_and_actions_renderer": {"feedback": {
                        "reaction_count": {"count": likes},
                        "comment_rendering_instance": {"comments": {"total_count": comments}},
                        "share_count": {"count": shares},
                    }}}}}}}},
        },
    }


class FakeGuest:
    """Stands in for FbGuest: canned feed, and a download that either writes a
    file or fails, so both media outcomes are reachable offline."""

    def __init__(self, stories=ALL, fail_download=False):
        self.stories = [story(p) if isinstance(p, str) else p for p in stories]
        self.fail_download = fail_download
        self.yielded = 0

    def feed_walk(self, page_url, page_id, cancel=None, max_posts=0):
        for st in self.stories:
            if max_posts and self.yielded >= max_posts:
                return
            self.yielded += 1
            yield st

    def download_media(self, url, folder, stem, kind="image", data_dir="."):
        if self.fail_download:
            raise fb.FbError("403 from fbcdn")
        os.makedirs(folder, exist_ok=True)
        ext = ".mp4" if kind == "video" else ".jpg"
        path = os.path.join(folder, f"{stem}{ext}")
        with open(path, "wb") as f:
            f.write(b"data")
        rel = os.path.relpath(path, data_dir).replace("\\", "/")
        return rel, "deadbeef", 4

    def fetch_post_preview(self, permalink):
        # offline stub: the tests' posts have no real permalink page
        return {}


def add_post(conn, pid, media_type, meta=None):
    db.upsert_post(conn, {
        "id": f"fb:{pid}", "source_id": SOURCE_ID, "external_id": pid,
        "permalink": f"https://www.facebook.com/pslatlanta/posts/{pid}",
        "media_type": media_type, "caption": "",
        "taken_at": "2022-01-01T00:00:00+00:00",
        "like_count": 1, "comment_count": 1, "share_count": 1,
        "view_count": None, "reactions": None, "tags": "[]",
        "meta": json.dumps(meta if meta is not None else {"guest": True}),
        "first_archived_at": "2026-01-01T00:00:00+00:00",
        "last_refreshed": "2026-01-01T00:00:00+00:00",
    })


def add_media(conn, pid, local_path):
    db.replace_media(conn, f"fb:{pid}", [{
        "position": 0, "kind": "video",
        "source_url": f"https://video.xx.fbcdn.net/{pid}.mp4",
        "local_path": local_path, "sha256": "abc", "size_bytes": 10,
        "archived_at": "2026-01-01T00:00:00+00:00",
    }])


def add_comment(conn, pid, cid):
    db.upsert_comment(conn, {
        "id": f"comment:{pid}_{cid}", "post_id": f"fb:{pid}",
        "external_id": cid, "parent_external_id": None,
        "author_id": None, "author_name": "someone",
        "author_username": None, "author_url": None, "text": "hi",
        "media_kind": None, "media_url": None, "media_path": None,
        "media_sha256": None, "created_at": "2021-01-01T00:00:00+00:00",
        "first_archived_at": "2026-01-01T00:00:00+00:00",
        "last_refreshed": "2026-01-01T00:00:00+00:00",
    })


def fixture():
    """1001 no rows -> repair; 1002 held -> skip; 1003 cleared -> repair;
    1004 text -> never; 1005 cleared but exhausted -> skip;
    1006 held with a stale recorded live count."""
    tmp = tempfile.mkdtemp(prefix="igarch_fb_repair_")
    conn = db.get_conn(tmp, SOURCE_ID)
    db.upsert_source(conn, {
        "id": SOURCE_ID, "platform": "facebook", "external_id": "100069189880405",
        "username": "pslatlanta", "name": "PSL Atlanta", "profile_url": PAGE_URL,
        "profile_pic_url": None, "profile_pic_path": None,
        "profile_pic_sha256": None,
        "meta": json.dumps({"guest": True, "page_url": PAGE_URL}),
        "created_at": "2026-01-01T00:00:00+00:00",
        "last_refreshed": "2026-01-01T00:00:00+00:00",
    })
    add_post(conn, "1001", "video")
    add_post(conn, "1002", "image")
    add_media(conn, "1002", "media/x/1002/item1.jpg")
    add_post(conn, "1003", "video")
    add_media(conn, "1003", None)
    add_post(conn, "1004", "text")
    add_post(conn, "1005", "video",
             meta={"guest": True, "media_repair_attempts": fb.FB_MEDIA_REPAIR_ATTEMPTS})
    add_media(conn, "1005", None)
    add_post(conn, "1006", "video", meta={"guest": True, "live_comment_count": 1})
    add_media(conn, "1006", "media/x/1006/item1.mp4")
    conn.commit()
    return tmp, conn


def repair(tmp, guest, **kw):
    arch = fb.FacebookArchiver(tmp)
    arch._guest_guest = lambda: guest
    arch._guest_comment_walk_nodes = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("comment walk must not run during media repair"))
    res = arch._guest_repair_media(SOURCE_ID, lambda *a, **k: None,
                                   cancel=lambda: False, **kw)
    return arch, res


calm()
fb.FbGuest._warm = lambda self, page, *a, **k: None

print("1/9 candidate selection")
tmp, conn = fixture()
_, res = repair(tmp, FakeGuest(), only=["fb:1001", "fb:1002", "fb:1003",
                                        "fb:1004", "fb:1005"])
check("only the gaps: 1001 (no rows) + 1003 (cleared) — not held/text/exhausted",
      res["needed"] == 2, str(res["needed"]))

print("\n2/9 repair produced media rows")
tmp, conn = fixture()
_, res = repair(tmp, FakeGuest())
rows = conn.execute(
    "SELECT post_id, local_path FROM media_files WHERE post_id IN "
    "('fb:1001','fb:1003') ORDER BY post_id").fetchall()
check("1001 and 1003 now hold a file",
      [r["post_id"] for r in rows] == ["fb:1001", "fb:1003"],
      str([dict(r) for r in rows]))
check("files exist on disk", all(
    r["local_path"] and os.path.exists(
        os.path.join(tmp, r["local_path"].replace("/", os.sep))) for r in rows))
check("1002's existing row untouched", conn.execute(
    "SELECT COUNT(*) n FROM media_files WHERE post_id='fb:1002'").fetchone()["n"] == 1)
check("repaired == 2, failed == 0",
      res["repaired"] == 2 and res["failed"] == 0, str(res))

print("\n3/9 comment walk suppressed")
check("no comment walk ran (it would have raised)", True)

print("\n4/9 live counts refreshed for posts passed on the way")
tmp, conn = fixture()
arch, res = repair(tmp, FakeGuest(), only=["fb:1003"])  # 1001, 1002 pass first
m = json.loads(conn.execute("SELECT meta FROM posts WHERE id='fb:1002'").fetchone()["meta"])
check("a post passed on the way got a fresh live count",
      m.get("live_comment_count") == 3, str(m))
c = conn.execute("SELECT comment_count, like_count, share_count FROM posts "
                 "WHERE id='fb:1002'").fetchone()
check("counts columns updated",
      (c["comment_count"], c["like_count"], c["share_count"]) == (3, 7, 2), str(dict(c)))
check("res.counts_refreshed counted", res["counts_refreshed"] >= 1, str(res["counts_refreshed"]))
m6 = json.loads(conn.execute("SELECT meta FROM posts WHERE id='fb:1006'").fetchone()["meta"])
check("the walk stops once nothing is left to repair (1006 never reached)",
      m6.get("live_comment_count") == 1, str(m6))

# A payload with no counts must never blank a recorded one: `_comments_complete`
# depends on that number, and the feed omits it for some posts.
nostory = story("1006")
nostory["comet_sections"]["feedback"] = {}
changed = arch._touch_post_counts(conn, "fb:1006", nostory)
m6 = json.loads(conn.execute("SELECT meta FROM posts WHERE id='fb:1006'").fetchone()["meta"])
check("count-less payload left the recorded count alone",
      changed is False and m6.get("live_comment_count") == 1, f"changed={changed} {m6}")

print("\n5/9 a download yielding no usable file is failed, not repaired")
tmp, conn = fixture()
_, res = repair(tmp, FakeGuest(fail_download=True))
check("counted as failed", res["failed"] == 2 and res["repaired"] == 0, str(res))
held = conn.execute(
    "SELECT COUNT(*) n FROM media_files WHERE post_id='fb:1001' "
    "AND local_path IS NOT NULL").fetchone()["n"]
check("no usable file recorded", held == 0, str(held))
m = json.loads(conn.execute("SELECT meta FROM posts WHERE id='fb:1001'").fetchone()["meta"])
check("attempt counter incremented", m.get("media_repair_attempts") == 1, str(m))

print("\n6/9 the give-up ceiling")
tmp, conn = fixture()
_, res = repair(tmp, FakeGuest(), only=["fb:1005"])
check("exhausted post is not a candidate", res["needed"] == 0, str(res["needed"]))

print("\n7/9 posts the feed never serves are reported")
tmp, conn = fixture()
_, res = repair(tmp, FakeGuest(stories=[]))
check("1001 + 1003 reported as still missing", res["still_missing"] == 2, str(res))
check("and named", sorted(res["missing_posts"]) == ["1001", "1003"], str(res["missing_posts"]))

print("\n8/9 only / max_posts scoping")
tmp, conn = fixture()
_, res = repair(tmp, FakeGuest(), only=["fb:1001"])
check("only= restricts to one post", res["needed"] == 1, str(res["needed"]))
guest4 = FakeGuest(stories=("1001", "1002"))
_, res = repair(tmp, guest4, max_posts=2)
check("max_posts bounds the walk", guest4.yielded == 2, str(guest4.yielded))

print("\n9/9 nothing missing is an honest no-op")
tmp, conn = fixture()
for pid in ("1001", "1003", "1005"):
    add_media(conn, pid, f"media/x/{pid}/item1.mp4")
conn.commit()
_, res = repair(tmp, FakeGuest(stories=[]))
check("nothing to do", res["needed"] == 0 and res["repaired"] == 0, str(res))

print("\n10/10 the root cause, and that repair heals it")
tmp, conn = fixture()
arch = fb.FacebookArchiver(tmp)
guest = FakeGuest()
arch._guest_guest = lambda: guest
try:
    arch._guest_archive_post(SOURCE_ID, story("2001"), PAGE_URL,
                             cancel=lambda: True)  # cancelled run
    check("a cancelled archive raises", False, "no JobCancelled")
except fb.JobCancelled:
    check("a cancelled archive raises JobCancelled", True)

row = conn.execute("SELECT media_type FROM posts WHERE id='fb:2001'").fetchone()
check("the post row was already committed", row is not None and
      row["media_type"] == "video", str(dict(row) if row else None))
check("with no media rows at all", conn.execute(
    "SELECT COUNT(*) n FROM media_files WHERE post_id='fb:2001'").fetchone()["n"] == 0)
check("and nothing on disk", not os.path.isdir(
    os.path.join(tmp, "media", "fb_100069189880405", "fb_2001")))
print("       ^ this is the whole bug: typed video, zero rows, zero files")

# Repair must pick exactly that post up and finish the job the cancel cut short.
_, res = repair(tmp, FakeGuest(stories=("2001",)))
held = conn.execute(
    "SELECT local_path FROM media_files WHERE post_id='fb:2001' "
    "AND local_path IS NOT NULL").fetchone()
check("repair recovered the cancelled post",
      res["repaired"] == 1 and held and os.path.exists(
          os.path.join(tmp, held["local_path"].replace("/", os.sep))), str(res))

print("\n11/12 a refreshed count un-freezes a thread judged complete")
# The whole point of refreshing counts mid-walk. A post the archive thinks is
# settled (stored >= the number it recorded) must become sweepable once the
# walk records a bigger live number, or a comment that arrives on an old post
# is invisible forever.
tmp, conn = fixture()
arch = fb.FacebookArchiver(tmp)
add_post(conn, "4001", "text", meta={"guest": True, "live_comment_count": 3})
for i in range(3):
    add_comment(conn, "4001", str(i))
conn.commit()
check("judged complete at 3 stored against a recorded 3",
      arch._comments_complete(conn, "fb:4001") is True)
changed = arch._touch_post_counts(conn, "fb:4001", story("4001", counts=(7, 5, 2)))
m = json.loads(conn.execute("SELECT meta FROM posts WHERE id='fb:4001'").fetchone()["meta"])
check("the walk recorded the bigger live count",
      changed is True and m.get("live_comment_count") == 5, str(m))
check("and the thread is sweepable again",
      arch._comments_complete(conn, "fb:4001") is False,
      "still judged complete after the count grew")

print("\n12/12 a post with no row at all is stored, media only")
# The other half of the interruption bug: a run killed before it reached a post
# leaves no row, so the media query above cannot see it and refresh only looks
# at the newest posts. The walk has already paid to see it, so store it —
# media-only, because the row is what the next refresh's comment sweep needs.
tmp, conn = fixture()
arch, res = repair(tmp, FakeGuest(stories=("1001", "3001")))
row = conn.execute("SELECT media_type FROM posts WHERE id='fb:3001'").fetchone()
check("the hole got a row", row is not None and row["media_type"] == "video",
      str(dict(row) if row else None))
check("counted as a hole, not as a repair",
      res["holes_filled"] == 1, str(res))
check("with a usable file on disk", conn.execute(
    "SELECT COUNT(*) n FROM media_files WHERE post_id='fb:3001' "
    "AND local_path IS NOT NULL").fetchone()["n"] == 1)
check("and it is now visible to the comment sweep",
      not arch._comments_complete(conn, "fb:3001"), "judged complete at 0 stored")
check("while an existing post still counts as a repair",
      res["repaired"] == 1, str(res))

print()
if FAILS:
    print(f"{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("all media-repair checks passed")
