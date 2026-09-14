"""Offline checks for the Facebook rate-limit rework and the Instagram
refresh crash. No network: every transport is stubbed.

Covers
  1. throttle: global serialisation, AIMD penalty/probe
  2. cooldown gate: escalation + forgiveness
  3. error classification (1675004 hard vs 1675011 soft field_exception)
  4. partial feed response carrying a soft throttle signal
  5. hard rate limit: gate + penalty + session rotation + no retry
  6. persistence across a restart (tuned rate + cooldown deadline)
  7. comment-completeness skip logic
  8. IgArchiver.refresh_user with an empty `stale` (the reported crash)
  9. a throttled feed walk aborts honestly instead of reporting "no posts"
 10. a burst of late rate-limit responses is ONE episode, not the whole ladder
 11. a request that paced while a sibling tripped the limiter parks itself
"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from archivr import db, fb, ig

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


# --------------------------------------------------------------- fake transport
WARM_HTML = '"LSD",[],{"token":"abc"}"client_revision":123'


class FakeResp:
    def __init__(self, status, text):
        self.status_code = status
        self.text = text


class FakeSession:
    """Offline stand-in for curl_cffi's Session: records calls, never dials."""

    def __init__(self, resp_text):
        self.resp_text = resp_text
        self.posts = 0
        self.gets = 0
        self.closed = False

    def post(self, *a, **k):
        self.posts += 1
        return FakeResp(200, self.resp_text)

    def get(self, *a, **k):
        self.gets += 1
        return FakeResp(200, WARM_HTML)

    def close(self):
        self.closed = True


def fresh_guest(resp_text, warm=True):
    """An FbGuest on a fake transport, already warmed so no GET is needed."""
    g = fb.FbGuest()
    g._s = FakeSession(resp_text)
    g._lsd = "abc"
    g._rev = "123"
    g._warmed_page = "https://www.facebook.com/example/" if warm else None
    return g


def fake_reset(self):
    """Swap in another offline session instead of a real curl_cffi one."""
    self._s = FakeSession(getattr(self._s, "resp_text", ""))
    self._warmed_page = None


_orig_reset = fb.FbGuest.reset_session
fb.FbGuest.reset_session = fake_reset


def calm():
    """Reset shared state between cases and keep pacing fast enough that the
    tests do not spend seconds sleeping."""
    fb.FB_COOLDOWN._until = 0.0
    fb.FB_COOLDOWN._escalation = 0
    fb.FB_COOLDOWN._trips = 0
    fb.FB_COOLDOWN._clean = 0
    fb.FB_THROTTLE.set_bounds(fast=0.001, slow=0.05)
    fb.FB_THROTTLE.set_delay(0.001)
    fb.FB_THROTTLE._penalties = 0


print("1/9 throttle pacing")
calm()
fb.FB_THROTTLE.set_delay(0.05)
t0 = time.monotonic()
for _ in range(5):
    fb.FB_THROTTLE.wait()
elapsed = time.monotonic() - t0
check("wait() spaces serial callers by the interval (~0.2s for 5 x 0.05s)",
      0.18 <= elapsed <= 0.45, f"elapsed={elapsed:.3f}s")

before = fb.FB_THROTTLE.delay()
fb.FB_THROTTLE.penalty()
after = fb.FB_THROTTLE.delay()
check("penalty() multiplies the delay (AIMD decrease)",
      after > before, f"{before:.4f} -> {after:.4f}")
check("penalty() respects the slow bound",
      after <= fb.FB_THROTTLE._slow + 1e-9, f"slow={fb.FB_THROTTLE._slow}")

fb.FB_THROTTLE.set_bounds(fast=0.02, slow=0.5)
fb.FB_THROTTLE.set_delay(0.4)
for _ in range(fb.FB_GUEST_PROBE_AFTER):
    fb.FB_THROTTLE.success()
check("success() probes faster after a clean streak",
      fb.FB_THROTTLE.delay() < 0.4, f"delay={fb.FB_THROTTLE.delay():.4f}")

print("2/9 cooldown gate")
calm()
# Each trip below is a *separate episode* (the gate is disarmed in between),
# which is the only thing that should climb the ladder. Sibling workers that
# report the same episode must not — that is group 10's job.
s1 = fb.FB_COOLDOWN.trigger("case")
fb.FB_COOLDOWN._until = 0.0
s2 = fb.FB_COOLDOWN.trigger("case")
fb.FB_COOLDOWN._until = 0.0
s3 = fb.FB_COOLDOWN.trigger("case")
check("separate episodes escalate 90 -> 180 -> 360",
      (s1, s2, s3) == (90.0, 180.0, 360.0), f"{s1}, {s2}, {s3}")
check("gate reports active with time left", fb.FB_COOLDOWN.state()["active"])
check("trips() counts every trip", fb.FB_COOLDOWN.trips() == 3)
fb.FB_COOLDOWN._until = time.time() - 1          # pretend it expired
for _ in range(fb.FB_COOLDOWN.CLEAN_TO_FORGIVE + 2):
    fb.FB_COOLDOWN.settle()
check("settle() forgives the ladder after a clean streak",
      fb.FB_COOLDOWN._escalation == 0)

print("3/9 throttling detection")
check("1675004 is a hard rate limit",
      fb._looks_rate_limited([{"code": 1675004, "message": "Rate limit exceeded"}]))
check("1675004 recognised by message alone",
      fb._looks_rate_limited([{"message": "You are going too fast: rate limit reached"}]))
check("1675011 is a soft throttle signal, not a hard limit",
      (not fb._looks_rate_limited([{"code": 1675011, "message": "cursor"}])
       and bool(fb._rate_limit_codes([{"code": 1675011}]))))
check("ordinary errors are not throttling",
      not fb._looks_rate_limited([{"code": 1, "message": "Unknown field"}]))

print("4/9 partial feed response carrying a soft throttle signal")
calm()
body = ('{"data":{"node":{"id":"1"}},"errors":[{"message":"cursor budget",'
        '"code":1675011}]}\r\n')
g = fresh_guest(body)
out = g._graphql("ProfileCometTimelineFeedRefetchQuery", "1", {},
                 "https://www.facebook.com/example/")
check("soft signal keeps the partial data", out == body)
check("soft signal slows the shared rate",
      fb.FB_THROTTLE._penalties == 1, f"penalties={fb.FB_THROTTLE._penalties}")
check("soft signal does NOT freeze every worker",
      not fb.FB_COOLDOWN.state()["active"])
check("soft signal does not rotate the session", g._s.posts == 1)

print("5/9 hard rate limit: gate + penalty + rotation + no retry")
calm()
resp = ('{"errors":[{"message":"Rate limit exceeded","severity":"CRITICAL",'
        '"code":1675004}]}\r\n')
g = fresh_guest(resp)
s_old = g._s
d0 = fb.FB_THROTTLE.delay()
out = g._graphql("ProfileCometTimelineFeedRefetchQuery", "1", {},
                 "https://www.facebook.com/example/")
check("hard limit returns no body", out is None)
check("hard limit arms the cooldown gate", fb.FB_COOLDOWN.state()["active"])
check("hard limit slows the shared rate", fb.FB_THROTTLE.delay() > d0,
      f"{d0:.4f} -> {fb.FB_THROTTLE.delay():.4f}")
check("the tripped session drops its cookies (fresh datr)", g._s is not s_old)

# a rate-limited request must not be re-issued: unarm the gate but keep the
# trip counter, so the only thing that can stop attempt 2 is the trip check
g2 = fresh_guest(resp)
s2 = g2._s                       # rotation swaps _s, so hold the first one
fb.FB_COOLDOWN._until = 0.0      # gate unarmed; only the trip counter can stop a retry
g2._graphql_retry("ProfileCometTimelineFeedRefetchQuery", "1", {},
                  "https://www.facebook.com/example/", attempts=3)
check("a rate-limited request is never retried into the flag",
      s2.posts == 1, f"post calls on the tripped session={s2.posts}")
check("no second session was ever asked to request",
      g2._s.posts == 0, f"post calls on the rotation={g2._s.posts}")

print("6/9 persistence across a restart")
calm()
tmp = tempfile.mkdtemp(prefix="igarch_fb_state_")
path = os.path.join(tmp, "fb_state.json")
fb.FB_COOLDOWN._until = time.time() + 300
fb.FB_THROTTLE.bind_state(path)     # first bind: this process "owns" the file
fb.FB_THROTTLE.set_bounds(fast=0.001, slow=8.0)
fb.FB_THROTTLE.set_delay(2.5)
check("state file written", os.path.exists(path))
saved = json.load(open(path, encoding="utf-8"))
check("tuned delay persisted", saved.get("request_delay") == 2.5,
      str(saved.get("request_delay")))
check("cooldown deadline persisted", saved.get("cooldown_until", 0) > time.time())

fb.FB_COOLDOWN._until = 0.0                 # simulate a fresh process
reloaded = fb._FbThrottle(fb.FB_GUEST_REQUEST_DELAY, fb.FB_GUEST_MIN_DELAY,
                          fb.FB_GUEST_MAX_DELAY)
reloaded.bind_state(path)
check("restart restores the slowed rate, not the aggressive default",
      reloaded.delay() > fb.FB_GUEST_REQUEST_DELAY,
      f"restored={reloaded.delay():.3f} base={fb.FB_GUEST_REQUEST_DELAY}")
check("restart re-arms the cooldown",
      fb.FB_COOLDOWN.state()["active"],
      f"left={fb.FB_COOLDOWN.state()['seconds_left']}s")
fb.FB_COOLDOWN._until = 0.0

print("7/9 comment-completeness skip")
calm()
tmp_db = tempfile.mkdtemp(prefix="igarch_fb_skip_")
source_id = "fb:123"
conn = db.get_conn(tmp_db, source_id)
post_id = "fb:111"
db.upsert_source(conn, {
    "id": source_id, "platform": "facebook", "external_id": "123",
    "username": "pslatlanta", "name": "PSL Atlanta",
    "profile_url": "https://www.facebook.com/pslatlanta/",
    "profile_pic_url": None, "profile_pic_path": None,
    "profile_pic_sha256": None, "meta": "{}",
    "created_at": "2026-01-01T00:00:00+00:00",
    "last_refreshed": "2026-01-01T00:00:00+00:00",
})
db.upsert_post(conn, {
    "id": post_id, "source_id": source_id, "external_id": "111",
    "permalink": "https://www.facebook.com/111", "media_type": "text",
    "caption": "", "taken_at": None, "like_count": 1, "comment_count": 3,
    "share_count": 0, "view_count": None, "reactions": None, "tags": "[]",
    "meta": json.dumps({"guest": True, "feedback_id": "111",
                        "live_comment_count": 3}),
    "first_archived_at": "2026-01-01T00:00:00+00:00",
    "last_refreshed": "2026-01-01T00:00:00+00:00",
})
for i in range(3):
    db.upsert_comment(conn, {
        "id": f"fb:c{i}", "post_id": post_id, "external_id": f"c{i}",
        "parent_external_id": None, "author_id": "fb:9", "author_name": "A",
        "author_username": None, "author_url": None, "text": "hi",
        "media_kind": None, "media_url": None, "media_path": None,
        "media_sha256": None, "created_at": None,
        "first_archived_at": "2026-01-01T00:00:00+00:00",
        "last_refreshed": "2026-01-01T00:00:00+00:00",
    })
conn.commit()
arch = fb.FacebookArchiver(tmp_db)
check("3 stored of 3 reported => complete (walk skipped)",
      arch._comments_complete(conn, post_id))
check("a fresh feed count of 10 => not complete (walk runs)",
      not arch._comments_complete(conn, post_id, {"comment_count": 10}))
check("a fresh feed count of 3 => complete",
      arch._comments_complete(conn, post_id, {"comment_count": 3}))
conn.execute("UPDATE posts SET meta = ? WHERE id = ?",
             (json.dumps({"guest": True}), post_id))
conn.commit()
check("no recorded live count falls back to the stored total",
      arch._comments_complete(conn, post_id))
check("an unknown post is never treated as complete",
      not arch._comments_complete(conn, "fb:does-not-exist"))

print("8/9 instagram refresh regression (empty stale list)")
tmp_ig = tempfile.mkdtemp(prefix="igarch_refresh_")
ig_source = "ig:melmanisonline"
iconn = db.get_conn(tmp_ig, ig_source)
db.upsert_source(iconn, {
    "id": ig_source, "platform": "instagram", "external_id": "1",
    "username": "melmanisonline", "name": "melmanisonline",
    "profile_url": None, "profile_pic_url": None, "profile_pic_path": None,
    "profile_pic_sha256": None, "meta": "{}",
    "created_at": "2026-01-01T00:00:00+00:00",
    "last_refreshed": "2026-01-01T00:00:00+00:00",
})
db.upsert_post(iconn, {
    "id": "ig:555", "source_id": ig_source, "external_id": "555",
    "permalink": "https://www.instagram.com/p/555", "media_type": "image",
    "caption": "", "taken_at": None, "like_count": 7, "comment_count": 2,
    "share_count": 0, "view_count": 0, "reactions": None, "tags": "[]",
    "meta": "{}", "first_archived_at": "2026-01-01T00:00:00+00:00",
    "last_refreshed": "2026-01-01T00:00:00+00:00",
})
iconn.commit()

archiver = ig.InstagramArchiver(tmp_ig)
ig.InstagramArchiver.is_logged_in = lambda self: False
ig.integrity.verify_source = lambda *a, **k: (True, 0)
# live counts identical to the archive => `stale` is empty, which is the exact
# shape that raised "local variable 'fetch_media' referenced before assignment"
archiver._bulk_live_counts = lambda *a, **k: {"555": {"like_count": 7,
                                                      "comment_count": 2}}
archiver._refresh_all_comments_parallel = lambda *a, **k: 0
try:
    res = archiver.refresh_user(ig_source)
    check("refresh with nothing stale completes", isinstance(res, dict), str(res))
except UnboundLocalError as e:
    check("refresh with nothing stale completes", False, f"UnboundLocalError: {e}")
except Exception as e:
    check("refresh with nothing stale completes", False, f"{type(e).__name__}: {e}")

print("9/9 throttled feed walk aborts honestly, not as 'no posts'")
calm()
g3 = fresh_guest("")


def dead_feed(page_url, page_id, cursor=None, max_pages=0, cancel=None,
              before=None):
    """A feed whose every request trips the limiter and returns nothing."""
    fb.FB_COOLDOWN.trigger("simulated")
    return
    yield  # pragma: no cover — makes this a generator like the real one


g3.feed_pages = dead_feed
try:
    list(g3.feed_walk("https://www.facebook.com/example/", "1"))
    check("throttled walk raises FbError", False, "no error raised")
except fb.FbError as e:
    msg = str(e)
    check("throttled walk raises FbError", "rate-limiting" in msg, msg[:64])
    check("throttled message is user-facing and actionable",
          "run it again" in msg and "cool off" in msg, msg[:90])

calm()
g4 = fresh_guest("")
fb.FB_COOLDOWN._until = 0.0


def empty_feed(page_url, page_id, cursor=None, max_pages=0, cancel=None,
               before=None):
    """A genuinely empty (or fully-walked) feed with no pushback at all."""
    return
    yield  # pragma: no cover


g4.feed_pages = empty_feed
try:
    got = list(g4.feed_walk("https://www.facebook.com/example/", "1"))
    check("an unthrottled empty walk still ends quietly", got == [])
except fb.FbError as e:
    check("an unthrottled empty walk still ends quietly", False, str(e)[:64])

print("10/11 a burst of late rate-limit responses is one episode, not a ladder")
calm()
check("a fresh gate starts at level 0 until the first trip",
      fb.FB_COOLDOWN._escalation == 0)
first = fb.FB_COOLDOWN.trigger("worker-a")
level_after_first = fb.FB_COOLDOWN._escalation
second = fb.FB_COOLDOWN.trigger("worker-b")
third = fb.FB_COOLDOWN.trigger("worker-c")
fourth = fb.FB_COOLDOWN.trigger("worker-d")
check("the first trip starts the ladder at the base rung",
      first == fb.FB_COOLDOWN.BASE_SECONDS, f"{first:.0f}s")
check("duplicates from siblings do not climb it",
      fb.FB_COOLDOWN._escalation == level_after_first,
      f"level={fb.FB_COOLDOWN._escalation}")
check("duplicates report the remaining pause, not a longer one",
      second <= first + 1.0 and fourth <= second + 1.0,
      f"{first:.0f} / {second:.0f} / {third:.0f} / {fourth:.0f}")

fb.FB_COOLDOWN._until = 0.0
clean_then_trip = fb.FB_COOLDOWN.trigger("worker-a")
check("a trip at an unarmed gate IS a new episode and climbs a rung",
      clean_then_trip > first and fb.FB_COOLDOWN._escalation == 2,
      f"{clean_then_trip:.0f}s level={fb.FB_COOLDOWN._escalation}")

print("11/11 a request that paced while a sibling tripped the limiter parks")
calm()
g5 = fresh_guest('{"data":{"ok":1}}\r\n')
slots = []
_orig_wait = fb.FB_THROTTLE.wait


def wait_while_a_sibling_trips():
    """Stand in for the shared pacer: the first slot is spent, and during it
    another worker's response trips the limiter."""
    slots.append(1)
    if len(slots) == 1:
        fb.FB_COOLDOWN._until = time.time() + 0.4


fb.FB_THROTTLE.wait = wait_while_a_sibling_trips
try:
    t0 = time.time()
    body = g5._graphql("ProfileCometTimelineFeedRefetchQuery", "1", {},
                       "https://www.facebook.com/example/")
    parked = time.time() - t0
finally:
    fb.FB_THROTTLE.wait = _orig_wait
check("it re-checked the gate after pacing and waited it out",
      parked >= 0.35, f"{parked:.2f}s (fired immediately before this fix)")
check("and left only after taking a fresh pacing slot",
      len(slots) == 2, f"slots={len(slots)}")
check("the request itself still lands once the gate lifts",
      g5._s.posts == 1 and body is not None, f"posts={g5._s.posts}")

fb.FB_COOLDOWN._until = 0.0
fb.FbGuest.reset_session = _orig_reset
print()
if FAILS:
    print(f"{len(FAILS)} failure(s): " + "; ".join(FAILS))
    sys.exit(1)
print("all checks passed")
