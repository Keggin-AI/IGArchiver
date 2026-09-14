"""Can the comment list serve more than 10 comments per request?

This matters far more than the feed: the archive holds 30k+ comments, so the
comment walk is where the request volume (and the rate limiting) actually is.
The Relay variables are the only settable knob, so sweep the plausible names:

  root:        count, commentsCount, first, limit
  pagination:  commentsAfterCount   (-1 today)
  replies:     repliesAfterCount    (-1 today)

Baseline first, then each variant, and report how many comments came back.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_COOLDOWN, FB_THROTTLE  # noqa: E402

FEEDBACK = "1392342683082048"          # the 503-comment reel
PAGE_URL = "https://www.facebook.com/pslatlanta/"
DELAY = float(os.environ.get("FB_PROBE_DELAY", "4.0"))

g = None


def root_vars(extra=None):
    v = {
        "commentsIntentToken": FbGuest.INTENT_ALL_COMMENTS,
        "feedLocation": "POST_PERMALINK_DIALOG", "feedbackSource": 2,
        "focusCommentID": None, "scale": 1, "useDefaultActor": False,
        "id": FbGuest._b64("feedback:" + FEEDBACK),
    }
    v.update(extra or {})
    v.update(FbGuest.COMMENT_PV)
    return v


def page_vars(cursor, extra=None):
    v = {
        "commentsAfterCount": -1, "commentsAfterCursor": cursor,
        "commentsBeforeCount": None, "commentsBeforeCursor": None,
        "commentsIntentToken": FbGuest.INTENT_ALL_COMMENTS,
        "feedLocation": "POST_PERMALINK_DIALOG", "focusCommentID": None,
        "scale": 1, "targetDialect": None, "useDefaultActor": False,
        "id": FbGuest._b64("feedback:" + FEEDBACK),
    }
    v.update(extra or {})
    v.update(FbGuest.COMMENT_PV)
    return v


def count_comments(body):
    if not body:
        return None, None
    return len(FbGuest.comment_ids_of(body)), body


def report(label, body, want):
    n, _ = count_comments(body)
    if n is None:
        print(f"{label:38s} -> NO RESPONSE", flush=True)
        return None
    note = "" if n == want else f"   <-- {n} vs {want} baseline"
    print(f"{label:38s} -> {n:3d} comments{note}", flush=True)
    return body


def main():
    global g
    # Honour a cooldown the running server is holding, so a probe can never
    # re-trip the limiter the archive is parked on.
    import time
    here = os.path.dirname(os.path.abspath(__file__))
    FB_THROTTLE.bind_state(os.path.join(here, "data", "fb_state.json"))
    wait = FB_COOLDOWN.until_wall() - time.time()
    if wait > 0:
        print(f"cooldown active ({wait:.0f}s left) — refusing to probe now",
              flush=True)
        return
    # Inherit the live tuned pace; never touch persisted tuning from a probe.
    print(f"probing at live pace {FB_THROTTLE.delay():.2f}s/request\n", flush=True)
    g = FbGuest()
    g._warm(PAGE_URL)

    print("baseline root page")
    base = g._graphql("CommentListComponentsRootQuery", FbGuest.DOC_COMMENTS,
                      root_vars(), PAGE_URL)
    n = report("   root (no size var)", base, 0)
    cursor = None
    if base:
        m = re.search(r'"end_cursor":"([^"]+)"', base)
        cursor = m.group(1) if m else None
        print(f"   cursor: {'yes' if cursor else 'NO'}")

    print("\n1/3 root page-size variable names")
    for extra in ({"count": 50}, {"commentsCount": 50}, {"first": 50},
                  {"limit": 50}):
        name = ", ".join(extra)
        body = g._graphql("CommentListComponentsRootQuery", FbGuest.DOC_COMMENTS,
                          root_vars(extra), PAGE_URL)
        report(f"   root + {name}", body, n)

    print("\n2/3 pagination page-size variable")
    if not cursor:
        print("   no cursor — skipped")
    else:
        body = g._graphql("CommentsListComponentsPaginationQuery",
                          FbGuest.DOC_COMMENTS_PAGE,
                          page_vars(cursor), PAGE_URL)
        report("   page (commentsAfterCount=-1)", body, 10)
        for extra in ({"commentsAfterCount": 50}, {"commentsAfterCount": 10},
                      {"count": 50}):
            name = ", ".join(f"{k}={v}" for k, v in extra.items())
            b = g._graphql("CommentsListComponentsPaginationQuery",
                           FbGuest.DOC_COMMENTS_PAGE,
                           page_vars(cursor, extra), PAGE_URL)
            report(f"   page + {name}", b, 10)

    print("\n3/3 reply expansion page size (a comment with 17 replies)")
    # pull a live expansion token for the 17-reply comment out of the fresh page
    nid = None
    tok = None
    if base:
        for cid in FbGuest.comment_ids_of(base):
            dec = FbGuest.decode_comment_id(cid) or ""
            if dec.endswith("1611445897028489"):
                i = base.find(f'"id":"{cid}"')
                if i >= 0:
                    m = re.search(r'"expansion_token":"([^"]+)"', base[i:i + 2500])
                    if m:
                        nid, tok = cid, m.group(1)
    if not (nid and tok):
        print("   no expansion token found for that comment — skipped")
        return
    for rcount in (-1, 50):
        v = {
            "clientKey": None, "expansionToken": tok,
            "feedLocation": "POST_PERMALINK_DIALOG", "focusCommentID": None,
            "repliesAfterCount": rcount, "repliesAfterCursor": None,
            "repliesBeforeCount": None, "repliesBeforeCursor": None,
            "scale": 1, "useDefaultActor": False,
            "id": FbGuest._b64("feedback:" +
                               (FbGuest.decode_comment_id(nid) or "").split(":")[-1]),
        }
        v.update(FbGuest.COMMENT_PV)
        b = g._graphql("Depth1CommentsListPaginationQuery", FbGuest.DOC_REPLIES,
                       v, PAGE_URL)
        got = len(FbGuest.comment_ids_of(b)) if b else None
        print(f"{'   replies + repliesAfterCount=' + str(rcount):38s} -> "
              f"{'NO RESPONSE' if got is None else f'{got} replies'} "
              f"(Facebook reports 17)")


if __name__ == "__main__":
    main()
