"""How much of a deep reply thread does ONE request return?

Found in the local archive: comment `1223222279994090_895828229900161` on reel
4325431851043851 has **487 stored replies**. That makes it the right test bed
for two questions the earlier probe could not answer, because every comment on
page 1 had only a handful of replies:

  1. does `repliesAfterCount: -1` mean "the whole list", or just "the default
     page"? (on the top-level comments connection -1 returned exactly 10, the
     default page, so this matters)
  2. is `expansionToken` actually required, or can any comment be expanded
     straight from its id? If it is not required, deep reply threads stop
     depending on the comment surfacing in a paged list at all.

Read-only against Facebook; 2-4 requests, cooldown-guarded.
"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_COOLDOWN, FB_THROTTLE  # noqa: E402

POST_ID = "1223222279994090"
COMMENT_ID = "895828229900161"          # stored with 487 replies
PERMALINK = "https://www.facebook.com/reel/4325431851043851/"
HERE = os.path.dirname(os.path.abspath(__file__))


def reply_vars(token, after_count):
    v = {
        "clientKey": None, "expansionToken": token,
        "feedLocation": "POST_PERMALINK_DIALOG", "focusCommentID": None,
        "repliesAfterCount": after_count, "repliesAfterCursor": None,
        "repliesBeforeCount": None, "repliesBeforeCursor": None,
        "scale": 1, "useDefaultActor": False,
        "id": FbGuest._b64(f"feedback:{POST_ID}_{COMMENT_ID}"),
    }
    v.update(FbGuest.COMMENT_PV)
    return v


def attempt(g, label, token, after_count):
    body = g._graphql("Depth1CommentsListPaginationQuery", FbGuest.DOC_REPLIES,
                      reply_vars(token, after_count), PERMALINK)
    if not body:
        print(f"{label:46s} -> NO RESPONSE", flush=True)
        return None
    ids = FbGuest.comment_ids_of(body)
    m = re.search(r'"end_cursor":"([^"]+)"', body)
    errs = re.findall(r'"code":(\d+),"api_error_code"', body)
    print(f"{label:46s} -> {len(ids):4d} replies, "
          f"cursor={'yes' if m else 'no '}, {len(body):>8,} bytes"
          f"{'  codes=' + ','.join(errs) if errs else ''}", flush=True)
    if not ids:
        snip = re.search(r'"debug_info":"([^"]{0,120})"', body)
        if snip:
            print(f"{'':46s}    debug_info: {snip.group(1)}", flush=True)
    return ids


def main():
    FB_THROTTLE.bind_state(os.path.join(HERE, "data", "fb_state.json"))
    if FB_COOLDOWN.until_wall() - time.time() > 0:
        print("cooldown active — aborting", flush=True)
        return
    print(f"pace {FB_THROTTLE.delay():.2f}s", flush=True)
    print(f"target: comment {POST_ID}_{COMMENT_ID} (487 replies stored)\n",
          flush=True)
    g = FbGuest()
    g._warm(PERMALINK)

    print("Q2: is expansionToken required?", flush=True)
    attempt(g, "token=None, repliesAfterCount=-1", None, -1)

    print("\nQ1: how deep does -1 go? (with a real token)", flush=True)
    # get a genuine token: the comment itself appears on the post's first
    # comment page only if it is top-level, which it is (it has replies) --
    # so page 1 is the cheapest place to look for it.
    body = g._graphql("CommentListComponentsRootQuery", FbGuest.DOC_COMMENTS, {
        "commentsIntentToken": FbGuest.INTENT_ALL_COMMENTS,
        "feedLocation": "POST_PERMALINK_DIALOG", "feedbackSource": 2,
        "focusCommentID": None, "scale": 1, "useDefaultActor": False,
        "id": FbGuest._b64("feedback:" + POST_ID),
        **FbGuest.COMMENT_PV,
    }, PERMALINK)
    tok = None
    want = None
    if body:
        print(f"   root page: {len(FbGuest.comment_ids_of(body))} comments, "
              f"total_count={FbGuest.comment_total(body)}", flush=True)
        for cid in FbGuest.comment_ids_of(body):
            dec = FbGuest.decode_comment_id(cid) or ""
            if not dec.endswith(COMMENT_ID):
                continue
            i = body.find(f'"id":"{cid}"')
            seg = body[i:i + 4000] if i >= 0 else ""
            mt = re.search(r'"expansion_token":"([^"]+)"', seg)
            mr = re.search(r'"replies_fields":\{[^}]*?"total_count":(\d+)', seg)
            if mt:
                tok = mt.group(1)
                want = int(mr.group(1)) if mr else None
                break
    if not tok:
        print("   target comment is not on page 1 — cannot get its token; "
              "stopping here", flush=True)
        return
    print(f"   got a live token (Facebook reports {want} replies)\n",
          flush=True)
    # `None` is what the real browser client sends and what the code used
    # before; `-1` is what the paging loop sends. Compare all three so the
    # choice is evidence-based rather than a guess about sentinel meaning.
    attempt(g, "token=live, repliesAfterCount=None", tok, None)
    attempt(g, "token=live, repliesAfterCount=-1", tok, -1)
    attempt(g, "token=live, repliesAfterCount=600", tok, 600)


if __name__ == "__main__":
    main()
