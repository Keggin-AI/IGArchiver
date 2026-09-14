"""Why does count=-1 return 0 stories? Print the actual response.

count=-1 came back as 885 bytes with no stories and no cursor while the
baseline was 532 KB of real data, so it is not "empty page" — it is either a
rejection (invalid variable) or a throttle. Those mean very different things,
so look at the body instead of guessing.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_COOLDOWN, FB_THROTTLE  # noqa: E402

PAGE_URL = "https://www.facebook.com/pslatlanta/"
PAGE_ID = "100069189880405"
HERE = os.path.dirname(os.path.abspath(__file__))


def feed_vars(extra):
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


def main():
    FB_THROTTLE.bind_state(os.path.join(HERE, "data", "fb_state.json"))
    if FB_COOLDOWN.until_wall() - time.time() > 0:
        print("cooldown active — aborting", flush=True)
        return
    g = FbGuest()
    g._warm(PAGE_URL)
    body = g._graphql("ProfileCometTimelineFeedRefetchQuery", FbGuest.DOC_FEED,
                      feed_vars({"count": -1}), PAGE_URL)
    print(f"body length: {len(body or '')}", flush=True)
    print("---- raw ----", flush=True)
    print((body or "")[:1200], flush=True)


if __name__ == "__main__":
    main()
