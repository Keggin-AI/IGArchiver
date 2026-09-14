"""Offline checks for the Facebook comment walk. No network: the transport is
stubbed and the payloads come from a real captured comment-list response
(probe_comment_body.json — facebook.com/reel/2489517154876738, 503 comments).

Covers
  1. reply_count_of / comment_total against the real payload
  2. a fresh walk only expands comments that actually have replies
  3. a walk that already holds every reply issues no expansion request
  4. page one proves a stored thread complete -> 1 request, 0 expansions
  5. the walk stops when Facebook repeats a cursor (was: looped to the cap)
  6. reply pagination stops on a repeated cursor (was: max_pages repeats)
  7. the walk reports complete/walk_total for the post row
"""
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from archivr import db, fb  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PAYLOAD = os.path.join(HERE, "probe_comment_body.json")
PAGE_URL = "https://www.facebook.com/reel/2489517154876738/"
SOURCE_ID = "fb:100069189880405"
POST_ID = "fb:999"
FEEDBACK = "1392342683082048"

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


RAW = json.load(open(PAYLOAD, encoding="utf-8"))["body"]
# one page only: null out the quoted comment cursors
ONE_PAGE = re.sub(r'"end_cursor":"[^"]+"', '"end_cursor":null', RAW)
# a body claiming the thread is only as big as what the test seeds
assert '"total_count":503' in RAW
SMALL = RAW.replace('"total_count":503', '"total_count":10')


def calm():
    fb.FB_COOLDOWN._until = 0.0
    fb.FB_COOLDOWN._escalation = 0
    fb.FB_COOLDOWN._trips = 0
    fb.FB_COOLDOWN._clean = 0
    fb.FB_THROTTLE.set_bounds(fast=0.001, slow=0.05)
    fb.FB_THROTTLE.set_delay(0.001)
    fb.FB_THROTTLE._penalties = 0


class FakeGuest:
    """Canned replies + a request counter. `pages` are served in order; the
    last one repeats once exhausted (so a repeated cursor is reproducible)."""

    def __init__(self, pages, reply_body=None):
        self.pages = list(pages)
        self.reply_body = reply_body
        self.list_calls = 0
        self.reply_calls = 0

    def reply_bodies(self, comment_b64, expansion_token, page_url,
                     max_pages=50, cancel=None):
        """Stands in for FbGuest.reply_bodies: one request, canned body."""
        self.reply_calls += 1
        if self.reply_body:
            yield self.reply_body

    def fetch_post_preview(self, permalink):
        return {}

    def _graphql_retry(self, name, doc_id, variables, referer, cancel=None,
                       attempts=3):
        if name in ("CommentListComponentsRootQuery",
                    "CommentsListComponentsPaginationQuery"):
            body = self.pages[min(self.list_calls, len(self.pages) - 1)]
            self.list_calls += 1
            return body
        if name == "Depth1CommentsListPaginationQuery":
            self.reply_calls += 1
            return self.reply_body
        return None


def fresh_db():
    tmp = tempfile.mkdtemp(prefix="igarch_fb_walk_")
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
    db.upsert_post(conn, {
        "id": POST_ID, "source_id": SOURCE_ID, "external_id": "999",
        "permalink": PAGE_URL, "media_type": "video", "caption": "",
        "taken_at": None, "like_count": None, "comment_count": None,
        "share_count": None, "view_count": None, "reactions": None,
        "tags": "[]", "meta": json.dumps({"guest": True}),
        "first_archived_at": "2026-01-01T00:00:00+00:00",
        "last_refreshed": "2026-01-01T00:00:00+00:00",
    })
    return tmp, conn


def seed_comment(conn, ext, parent=None):
    db.upsert_comment(conn, {
        "id": f"fb:{ext}", "post_id": POST_ID, "external_id": ext,
        "parent_external_id": parent, "author_id": "fb:1", "author_name": "A",
        "author_username": None, "author_url": None, "text": "seed",
        "media_kind": None, "media_url": None, "media_path": None,
        "media_sha256": None, "created_at": None,
        "first_archived_at": "2026-01-01T00:00:00+00:00",
        "last_refreshed": "2026-01-01T00:00:00+00:00",
    })


def walk(tmp, guest, conn=None):
    arch = fb.FacebookArchiver(tmp)
    arch._guest_guest = lambda: guest
    return arch._guest_comment_walk_nodes(
        SOURCE_ID, POST_ID, "999", FEEDBACK, PAGE_URL, cancel=lambda: False)


print("1/9 reply-count and total extraction (real payload)")
fb.FbGuest._warm = lambda self, page, *a, **k: None
counts = {}
uniq = {}

warm = fb.FbGuest()
warm._s = None
for c in fb.FbGuest.parse_stream(RAW):
    stack = [c.get("data") or {}]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if cur.get("__typename") == "Comment" and "body" in cur and "author" in cur:
                uniq.setdefault(cur.get("id"), cur)
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
for nid, node in uniq.items():
    counts[str(fb.FbGuest.decode_comment_id(nid)).split("_")[-1]] = \
        fb.FbGuest.reply_count_of(node)

check("10 comments parsed from the real payload", len(uniq) == 10,
      f"got {len(uniq)}")
check("comment_total reads Facebook's own total (503)",
      fb.FbGuest.comment_total(RAW) == 503,
      f"got {fb.FbGuest.comment_total(RAW)}")
check("3 of the 10 comments report zero replies",
      sum(1 for v in counts.values() if v == 0) == 3,
      f"counts={sorted(counts.values())}")
check("one comment reports 17 replies", counts.get("1611445897028489") == 17,
      f"got {counts.get('1611445897028489')}")
check("a node without replies_fields reads as unknown, not zero",
      fb.FbGuest.reply_count_of({}) is None)

print("\n2/9 a fresh walk skips expansion for reply-less comments")
calm()
tmp, conn = fresh_db()
g = FakeGuest([ONE_PAGE], reply_body=None)
new, complete, total = walk(tmp, g, conn)
check("10 top-level comments stored", new == 10, f"new={new}")
check("expansion requested only for the 7 comments with replies",
      g.reply_calls == 7, f"calls={g.reply_calls} (would be 10 unskipped)")
check("walk reports the live total it saw", total == 503, f"total={total}")
check("walk ran to the natural end of the page (complete)",
      complete is True, f"complete={complete}")

print("\n3/9 replies already stored => no expansion request at all")
calm()
tmp, conn = fresh_db()
# seed exactly what the walk stores: external_id is the comment's legacy fbid,
# a reply's parent_external_id is the comment's decoded composite id
seeded = 0
for nid, node in uniq.items():
    legacy = str(node.get("legacy_fbid"))
    seed_comment(conn, legacy)
    seeded += 1
    parent = str(fb.FbGuest.decode_comment_id(nid)).split(":")[-1]
    for i in range(fb.FbGuest.reply_count_of(node) or 0):
        seed_comment(conn, f"r_{legacy}_{i}", parent=parent)
        seeded += 1
conn.commit()
g = FakeGuest([ONE_PAGE], reply_body=None)
new, complete, total = walk(tmp, g, conn)
check("no new comments (everything already stored)", new == 0,
      f"new={new} seeded={seeded}")
check("every fully-stored reply thread costs no request",
      g.reply_calls == 0, f"calls={g.reply_calls} (was 7)")

print("\n4/9 page one proves a stored thread complete: 1 request, no expansions")
calm()
tmp, conn = fresh_db()
for node in uniq.values():
    seed_comment(conn, str(node.get("legacy_fbid")))
conn.commit()
g = FakeGuest([SMALL, SMALL, SMALL], reply_body=None)
new, complete, total = walk(tmp, g, conn)
check("exactly one list request (stored 10 >= reported 10)",
      g.list_calls == 1, f"calls={g.list_calls}")
check("zero expansion requests", g.reply_calls == 0, f"calls={g.reply_calls}")
check("reported complete", complete is True, f"complete={complete}")

print("\n5/9 a repeated cursor stops the walk instead of looping to the cap")
calm()
tmp, conn = fresh_db()
g = FakeGuest([RAW], reply_body=None)   # same cursor every page
new, complete, total = walk(tmp, g, conn)
check("the walk made 2 list requests, not FB_GUEST_MAX_COMMENT_PAGES",
      g.list_calls == 2, f"calls={g.list_calls} cap={fb.FB_GUEST_MAX_COMMENT_PAGES}")
check("a cut-short walk is not reported as complete",
      complete is False, f"complete={complete}")

print("\n6/9 reply pagination stops on a repeated cursor")
calm()
reply = ('{"data":{"id":"Y29tbWVudDox","body":{"text":"r"},'
         '"author":{"id":"1","name":"A"},'
         '"feedback":{"replies_fields":{"count":0}}},"end_cursor":"SAME"}')
real = fb.FbGuest()
real._s = None
calls = {"n": 0}


def fake_retry(name, doc_id, variables, referer, cancel=None, attempts=3):
    calls["n"] += 1
    return reply


real._graphql_retry = fake_retry
bodies = list(real.reply_bodies("Y29tbWVudDox", "tok", PAGE_URL, max_pages=50,
                                cancel=lambda: False))
check("reply pagination stopped after the repeat (2 calls, not 50)",
      calls["n"] == 2, f"calls={calls['n']}")
check("two bodies yielded (the repeat costs one extra request, then stops)",
      len(bodies) == 2, f"bodies={len(bodies)}")

print("\n7/9 the archived post records what the walk learned")
calm()
tmp, conn = fresh_db()
g = FakeGuest([ONE_PAGE], reply_body=None)
arch = fb.FacebookArchiver(tmp)
arch._guest_guest = lambda: g
arch._guest_archive_post(SOURCE_ID, {
    "post_id": "999", "creation_time": 1787936394,
    "permalink_url": PAGE_URL,
    "feedback": {"id": fb.FbGuest._b64(f"feedback:{FEEDBACK}")},
    "comet_sections": {"content": {"story": {"message": {"text": "hi"},
                                             "wwwURL": PAGE_URL}}},
}, PAGE_URL, cancel=lambda: False)
row = conn.execute("SELECT meta FROM posts WHERE id = ?", (POST_ID,)).fetchone()
meta = json.loads(row["meta"])
check("walk_total recorded even though the feed story had no count",
      meta.get("walk_total") == 503, f"meta={meta}")
check("comments_complete recorded", meta.get("comments_complete") is True,
      f"meta={meta}")
check("feed live count stays None (not fabricated from the walk)",
      meta.get("live_comment_count") is None, f"meta={meta}")

print("\n8/9 a soft-throttled page is not the end of the thread")
calm()
tmp, conn = fresh_db()
# a cursor but zero comment nodes = partial response, must NOT read complete
NO_NODES = ('{"data":{"node":{"id":"Y29tbWVudDox"}}, '
            '"end_cursor":"MORE"}')
g = FakeGuest([NO_NODES], reply_body=None)
new, complete, total = walk(tmp, g, conn)
check("a cursor with no comments leaves the walk incomplete",
      complete is False, f"complete={complete}")
check("and it stopped instead of spinning", g.list_calls == 1,
      f"calls={g.list_calls}")

print("\n9/9 settled threads are skipped, grown ones are not")
calm()
tmp, conn = fresh_db()
for node in list(uniq.values())[:5]:
    seed_comment(conn, str(node.get("legacy_fbid")))
conn.commit()


def settled(**meta):
    m = dict(meta)
    conn.execute("UPDATE posts SET meta = ? WHERE id = ?",
                 (json.dumps(m), POST_ID))
    conn.commit()
    arch = fb.FacebookArchiver(tmp)
    return arch._comments_complete, m

# a finished walk (5 of the 7 Facebook counts, 2 are hidden from guests)
conn.execute("UPDATE posts SET comment_count = 7 WHERE id = ?", (POST_ID,))
conn.commit()
fn, _ = settled(guest=True, live_comment_count=7, walk_total=7,
                comments_complete=True)
check("a finished walk stays settled when Facebook reports no growth", fn(conn, POST_ID))
check("a fresh count that GREW un-settles it",
      not fn(conn, POST_ID, {"comment_count": 12}))
check("growth recorded at archive time un-settles it",
      not fn(conn, POST_ID, {"comment_count": 9}))
fn, _ = settled(guest=True, live_comment_count=7, walk_total=7,
                comments_complete=False)
check("a walk cut short by throttling is never settled", fn(conn, POST_ID) is False)
fn, _ = settled(guest=True)
check("a post with no counts at all is walked", fn(conn, POST_ID) is False)
check("an unknown post is never complete",
      fn(conn, "fb:not-a-post") is False)
# the same rule the refresh sweep uses, with a fresh feed count
fn, _ = settled(guest=True, live_comment_count=7, walk_total=7,
                comments_complete=True)
check("the sweep honours a fresh unchanged count", fn(conn, POST_ID))
check("the sweep walks a post that grew",
      not fn(conn, POST_ID, {"comment_count": 30}))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all comment-walk checks passed")
