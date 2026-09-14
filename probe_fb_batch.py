"""Can several GraphQL operations ride in ONE HTTP request?

The feed hard-caps at 3 stories per request, and the limiter counts requests,
so the only remaining multiply is amortising requests. `/api/graphqlbatch/` is
the web client's classic multiplexing endpoint: it takes a `batch` parameter
holding several sub-requests and returns several responses over one socket.

If it works, a feed walk can ask for N independent beforeTime windows at once
(each window is an independent cursor, so they don't depend on each other),
and the comment sweep can fetch several posts' comment lists per request.
"""
import json
import os
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_THROTTLE  # noqa: E402

PAGE_URL = "https://www.facebook.com/pslatlanta/"
PAGE_ID = "100069189880405"
BATCH_URL = "https://www.facebook.com/api/graphqlbatch/"
DELAY = float(os.environ.get("FB_PROBE_DELAY", "4.0"))

g = FbGuest()


def feed_vars(before=None):
    v = {
        "afterTime": None, "beforeTime": before, "count": 3, "cursor": None,
        "feedLocation": "TIMELINE", "feedbackSource": 0, "focusCommentID": None,
        "memorializedSplitTimeFilter": None, "omitPinnedPost": True,
        "postedBy": None, "privacy": None,
        "privacySelectorRenderLocation": "COMET_STREAM",
        "referringStoryRenderLocation": None, "renderLocation": "timeline",
        "scale": 1, "stream_count": 1, "taggedInOnly": None,
        "trackingCode": None, "useDefaultActor": False, "id": PAGE_ID,
    }
    v.update(FbGuest.FEED_PV)
    return v


def op_body(variables, name="ProfileCometTimelineFeedRefetchQuery",
            doc=FbGuest.DOC_FEED):
    form = {
        "av": "0", "__aaid": "0", "__user": "0", "__a": "1", "__req": "g",
        "__hs": "20708.HYP:comet_loggedout_pkg.2.1...0", "dpr": "1",
        "__ccg": "EXCELLENT", "__rev": g._rev, "__s": "x", "__hsi": "0",
        "__comet_req": "15", "lsd": g._lsd, "jazoest": "22542",
        "__spin_r": g._rev, "__spin_b": "trunk", "__spin_t": str(int(time.time())),
        "__crn": "comet.fbweb.CometProfilePlusLoggedOutRoute",
        "fb_api_caller_class": "RelayModern",
        "fb_api_req_friendly_name": name, "server_timestamps": "true",
        "variables": json.dumps(variables, separators=(",", ":")),
        "doc_id": doc,
    }
    return urllib.parse.urlencode(form)


def post_batch(subs):
    body = json.dumps([
        {"method": "POST", "relative_url": "/api/graphql/", "body": b}
        for b in subs
    ])
    return g._s.post(BATCH_URL, headers={
        "content-type": "application/x-www-form-urlencoded",
        "origin": "https://www.facebook.com",
        "referer": PAGE_URL,
        "x-fb-friendly-name": "GraphQLBatchRequest",
        "x-fb-lsd": g._lsd,
    }, data={"batch": body}, timeout=60)


def summarize(label, text):
    """Count stories across every sub-response in the payload."""
    total = 0
    parts = 0
    try:
        lines = [json.loads(l) for l in text.split("\r\n") if l.strip()]
    except Exception:
        print(f"{label}: unparseable ({len(text)} bytes): {text[:160]!r}")
        return 0
    for line in lines:
        if not isinstance(line, dict):
            continue
        inner = line.get("body")
        if isinstance(inner, str):
            parts += 1
            total += len(FbGuest.stories_of(inner))
        elif line.get("data"):
            total += len(FbGuest.stories_of(json.dumps(line)))
    print(f"{label}: {len(lines)} lines, {parts} sub-bodies, "
          f"{total} stories, {len(text)} bytes")
    for line in lines[:3]:
        if isinstance(line, dict) and not line.get("body"):
            print(f"    line sample: {json.dumps(line)[:200]}")
    return total


def main():
    FB_THROTTLE.set_delay(DELAY)
    g._warm(PAGE_URL)
    print(f"probing {BATCH_URL} — pacing {DELAY}s\n")

    # two independent windows: newest, and everything before a chosen timestamp
    t0 = int(time.time()) - 30 * 86400
    subs = [op_body(feed_vars()), op_body(feed_vars(before=t0))]

    print("1/2 batch of 2 feed operations, one HTTP request")
    r = post_batch(subs)
    print(f"   HTTP {r.status_code}  content-type={r.headers.get('content-type')}")
    summarize("   batch", r.text)

    print("\n2/2 control: one of those operations on its own (1 request each)")
    body = g._graphql("ProfileCometTimelineFeedRefetchQuery", FbGuest.DOC_FEED,
                      feed_vars(before=t0), PAGE_URL)
    summarize("   single", body or "")


if __name__ == "__main__":
    main()
