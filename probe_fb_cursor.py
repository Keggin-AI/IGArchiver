"""Which `end_cursor` is the comments connection's, and can replies come
in one page?

The root comments payload nests `replies_connection.page_info.end_cursor`
inside every comment node, and the walk grabs the FIRST `end_cursor` in the
body with a plain regex. If that first match belongs to a comment's (often
empty) replies connection, the walk feeds a replies cursor into
`commentsAfterCursor` — which pages nothing.

This settles it with the fewest possible requests:
  1. root page -> list every end_cursor in order, with the keys near it
  2. paginate with the FIRST cursor   (what the walk uses today)
  3. paginate with the LAST  cursor   (the top-level one, if nested-first)
Then test `repliesAfterCount` on a comment that actually has replies.
"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_COOLDOWN, FB_THROTTLE  # noqa: E402

FEEDBACK = "1392342683082048"          # the reel with ~500 comments
PAGE_URL = "https://www.facebook.com/reel/2489517154876738/"
HERE = os.path.dirname(os.path.abspath(__file__))


def root_vars():
    v = {
        "commentsIntentToken": FbGuest.INTENT_ALL_COMMENTS,
        "feedLocation": "POST_PERMALINK_DIALOG", "feedbackSource": 2,
        "focusCommentID": None, "scale": 1, "useDefaultActor": False,
        "id": FbGuest._b64("feedback:" + FEEDBACK),
    }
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


def cursors_with_context(body):
    """Every end_cursor in order, with the 90 chars before it so we can see
    which connection it belongs to."""
    out = []
    for m in re.finditer(r'"end_cursor":"([^"]+)"', body):
        pre = body[max(0, m.start() - 90):m.start()]
        pre = pre.replace("\\n", " ")[-70:]
        out.append((m.group(1), pre))
    return out


def n_comments(body):
    return len(FbGuest.comment_ids_of(body)) if body else None


def main():
    FB_THROTTLE.bind_state(os.path.join(HERE, "data", "fb_state.json"))
    if FB_COOLDOWN.until_wall() - time.time() > 0:
        print("cooldown active — aborting", flush=True)
        return
    print(f"pace {FB_THROTTLE.delay():.2f}s\n", flush=True)
    g = FbGuest()
    g._warm(PAGE_URL)

    base = g._graphql("CommentListComponentsRootQuery", FbGuest.DOC_COMMENTS,
                      root_vars(), PAGE_URL)
    if not base:
        print("root page FAILED", flush=True)
        return
    cur = cursors_with_context(base)
    print(f"root page: {n_comments(base)} comments, "
          f"total_count={FbGuest.comment_total(base)}", flush=True)
    print(f"  end_cursor count in body: {len(cur)}", flush=True)
    for i, (c, pre) in enumerate(cur[:4]):
        print(f"  [{i}] ...{pre}\n       -> {c[:28]}...", flush=True)

    if not cur:
        print("no cursors — cannot test pagination", flush=True)
        return

    first, last = cur[0][0], cur[-1][0]
    for label, c in (("FIRST (walk uses this)", first),
                     ("LAST  (top-level?)", last)):
        body = g._graphql("CommentsListComponentsPaginationQuery",
                          FbGuest.DOC_COMMENTS_PAGE, page_vars(c), PAGE_URL)
        n = n_comments(body)
        print(f"page with {label:22s} -> "
              f"{'NO RESPONSE' if n is None else f'{n} comments'}", flush=True)

    # repliesAfterCount: can one request return a whole replies list?
    tok = None
    want = None
    for cid in FbGuest.comment_ids_of(base):
        i = base.find(f'"id":"{cid}"')
        if i < 0:
            continue
        seg = base[i:i + 3000]
        mt = re.search(r'"expansion_token":"([^"]+)"', seg)
        mr = re.search(r'"replies_fields":\{[^}]*?"total_count":(\d+)', seg)
        if mt and mr and int(mr.group(1)) > 0:
            tok, want = mt.group(1), int(mr.group(1))
            break
    if not tok:
        print("no comment with replies on page 1 — reply test skipped",
              flush=True)
        return
    reply_fb = FbGuest._b64("feedback:" + FEEDBACK)
    for rcount in (-1, want + 5):
        v = {
            "clientKey": None, "expansionToken": tok,
            "feedLocation": "POST_PERMALINK_DIALOG", "focusCommentID": None,
            "repliesAfterCount": rcount, "repliesAfterCursor": None,
            "repliesBeforeCount": None, "repliesBeforeCursor": None,
            "scale": 1, "useDefaultActor": False, "id": reply_fb,
        }
        v.update(FbGuest.COMMENT_PV)
        body = g._graphql("Depth1CommentsListPaginationQuery",
                          FbGuest.DOC_REPLIES, v, PAGE_URL)
        n = n_comments(body)
        print(f"repliesAfterCount={rcount:<4} -> "
              f"{'NO RESPONSE' if n is None else f'{n} replies'} "
              f"(Facebook reports {want})", flush=True)


if __name__ == "__main__":
    main()
