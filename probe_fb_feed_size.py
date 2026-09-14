"""Can the logged-out profile feed serve more than 3 posts per request?

That single fact is the Instagram lesson: IG's list endpoint honours a 750-post
page, so it sidesteps its limiter by making far fewer requests. Facebook's own
client asks for count=3, but that may just be what the client wants, not a
server cap — so probe it:

  1. count sweep          3 / 10 / 30 / 100 / 750
  2. stream_count         1 / 5
  3. batched ops          several feed operations in ONE http request
  4. count on a live cursor (not just the first page)

Costs one request per probe row against a currently-warm IP, paced at 4s.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_THROTTLE  # noqa: E402

PAGE_URL = "https://www.facebook.com/pslatlanta/"
PAGE_ID = "100069189880405"
DELAY = float(os.environ.get("FB_PROBE_DELAY", "4.0"))

g = None


def vars_for(count, stream_count=1, cursor=None, before=None):
    v = {
        "afterTime": None, "beforeTime": before, "count": count,
        "cursor": cursor, "feedLocation": "TIMELINE", "feedbackSource": 0,
        "focusCommentID": None, "memorializedSplitTimeFilter": None,
        "omitPinnedPost": True, "postedBy": None, "privacy": None,
        "privacySelectorRenderLocation": "COMET_STREAM",
        "referringStoryRenderLocation": None, "renderLocation": "timeline",
        "scale": 1, "stream_count": stream_count, "taggedInOnly": None,
        "trackingCode": None, "useDefaultActor": False, "id": PAGE_ID,
    }
    v.update(FbGuest.FEED_PV)
    return v


def report(label, body):
    if not body:
        print(f"{label:34s} -> NO RESPONSE (rate limited / refused)")
        return None
    stories = FbGuest.stories_of(body)
    ids = []
    for st in stories:
        pid = st.get("post_id") or FbGuest.decode_story_id(st.get("id") or "")
        if pid:
            ids.append(pid)
    dt = sorted({st.get("creation_time") for st in stories if st.get("creation_time")})
    m = re.search(r'"end_cursor":"([^"]+)"', body)
    errs = [e for c in FbGuest.parse_stream(body)
            for e in (c.get("errors") or []) if isinstance(e, dict)]
    span = f"{dt[0]}..{dt[-1]}" if dt else "-"
    print(f"{label:34s} -> {len(stories):4d} stories ({len(set(ids))} unique) "
          f"cursor={'yes' if m else 'NO'} bytes={len(body)}")
    print(f"{'':34s}    times {span}")
    if errs:
        print(f"{'':34s}    ERRORS: {json.dumps(errs)[:200]}")
    return m.group(1) if m else None


def main():
    global g
    FB_THROTTLE.set_delay(DELAY)
    g = FbGuest()
    g._warm(PAGE_URL)
    print(f"page {PAGE_URL} — pacing {DELAY}s\n")

    print("1/4 count sweep (first page, no cursor)")
    body3 = None
    for count in (3, 10, 30, 100, 750):
        body = g._graphql("ProfileCometTimelineFeedRefetchQuery", FbGuest.DOC_FEED,
                          vars_for(count), PAGE_URL)
        if count == 3:
            body3 = body
        report(f"   count={count}", body)

    print("\n2/4 stream_count")
    for sc in (2, 5):
        body = g._graphql("ProfileCometTimelineFeedRefetchQuery", FbGuest.DOC_FEED,
                          vars_for(3, stream_count=sc), PAGE_URL)
        report(f"   count=3 stream_count={sc}", body)

    print("\n3/4 count on a live cursor (= load-more page)")
    cur = None
    if body3:
        m = re.search(r'"end_cursor":"([^"]+)"', body3)
        cur = m.group(1) if m else None
    if not cur:
        print("   no cursor available — skipped")
    else:
        for count in (3, 30):
            body = g._graphql("ProfileCometTimelineFeedRefetchQuery",
                              FbGuest.DOC_FEED, vars_for(count, cursor=cur), PAGE_URL)
            report(f"   cursor page, count={count}", body)

    print("\n4/4 batched operations in one HTTP request")


if __name__ == "__main__":
    main()
