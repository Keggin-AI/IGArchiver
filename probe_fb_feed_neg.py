"""Does the FEED op honour count=-1 (Relay's "give me everything")?

The earlier feed sweep tested positive counts (3/10/30/100/750) and got 3
stories every time. `-1` is a different animal: on the reply connection it
came back with the whole list where `None` meant "default page". So test the
negative / null sentinels on the feed too:

    count       = -1          (and stream_count = -1)
    count       = 0
    count       = None        (omitted-style)
    stream_count= -1 alone

Everything else is copied from the real `feed_pages()` variables so the only
difference is the value under test. 4 requests, cooldown-guarded.
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_COOLDOWN, FB_THROTTLE  # noqa: E402

PAGE_URL = "https://www.facebook.com/pslatlanta/"
PAGE_ID = "100069189880405"
HERE = os.path.dirname(os.path.abspath(__file__))


def feed_vars(extra):
    """Exactly feed_pages()' variables, with `extra` overriding."""
    v = {
        "afterTime": None, "beforeTime": None, "count": 3,
        "cursor": None, "feedLocation": "TIMELINE",
        "feedbackSource": 0, "focusCommentID": None,
        "memorializedSplitTimeFilter": None, "omitPinnedPost": True,
        "postedBy": None, "privacy": None,
        "privacySelectorRenderLocation": "COMET_STREAM",
        "referringStoryRenderLocation": None, "renderLocation": "timeline",
        "scale": 1, "stream_count": 1, "taggedInOnly": None,
        "trackingCode": None, "useDefaultActor": False,
        "id": PAGE_ID,
    }
    v.update(FbGuest.FEED_PV)
    v.update(extra)
    return v


def report(g, label, extra):
    body = g._graphql("ProfileCometTimelineFeedRefetchQuery", FbGuest.DOC_FEED,
                      feed_vars(extra), PAGE_URL)
    if not body:
        print(f"{label:34s} -> NO RESPONSE", flush=True)
        return
    stories = FbGuest.stories_of(body)
    m = re.search(r'"end_cursor":"([^"]+)"', body)
    ids = []
    for st in stories:
        pid = st.get("post_id") or FbGuest.decode_story_id(st.get("id") or "")
        if pid:
            ids.append(pid)
    print(f"{label:34s} -> {len(stories):3d} stories, "
          f"cursor={'yes' if m else 'NO '}, "
          f"{len(body):>9,} bytes", flush=True)
    if len(stories) > 3:
        print(f"{'':34s}    UNIQUE POSTS: {len(set(ids))}  "
              f"<-- MORE THAN 3!", flush=True)
        print(f"{'':34s}    {ids[:12]}", flush=True)


def main():
    FB_THROTTLE.bind_state(os.path.join(HERE, "data", "fb_state.json"))
    if FB_COOLDOWN.until_wall() - time.time() > 0:
        print("cooldown active — aborting", flush=True)
        return
    print(f"pace {FB_THROTTLE.delay():.2f}s\n", flush=True)
    g = FbGuest()
    g._warm(PAGE_URL)

    report(g, "baseline count=3", {})
    report(g, "count=-1", {"count": -1})
    report(g, "count=-1 stream_count=-1",
           {"count": -1, "stream_count": -1})
    report(g, "stream_count=-1 (count=3)", {"stream_count": -1})
    report(g, "count=0", {"count": 0})
    report(g, "count=None", {"count": None})


if __name__ == "__main__":
    main()
