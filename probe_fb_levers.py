"""Two remaining levers for fewer requests per thread.

A) repliesAfterCount — can one request return a whole replies list?
   (fixed: the expansion `id` must be the COMMENT's feedback
   `feedback:<post>_<comment>`, not the post's)

B) Does Facebook server-render comments into the non-JS permalink HTML?
   If yes, one HTML fetch could replace a ~50-request comment walk. The
   profile HTML is a JS shell, but a POST permalink is a different surface
   (FB serves crawlers/noscript a fallback). Tested both plain and with
   `?_fb_noscript=1`, which is the documented way to force that fallback.

Kept to <=6 requests total so a running archive is barely affected.
"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_COOLDOWN, FB_THROTTLE  # noqa: E402

FEEDBACK = "1392342683082048"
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


def reply_vars(comment_b64, tok, after_count):
    dec = FbGuest.decode_comment_id(comment_b64) or ""
    reply_fb = "feedback:" + dec.split(":")[-1]
    v = {
        "clientKey": None, "expansionToken": tok,
        "feedLocation": "POST_PERMALINK_DIALOG", "focusCommentID": None,
        "repliesAfterCount": after_count, "repliesAfterCursor": None,
        "repliesBeforeCount": None, "repliesBeforeCursor": None,
        "scale": 1, "useDefaultActor": False,
        "id": FbGuest._b64(reply_fb),
    }
    v.update(FbGuest.COMMENT_PV)
    return v


def test_replies(g, base):
    """Find a comment whose replies are behind the fold, then compare page
    sizes. -1 (what we send today) vs a value larger than the real count."""
    cand = None
    for cid in FbGuest.comment_ids_of(base):
        i = base.find(f'"id":"{cid}"')
        if i < 0:
            continue
        seg = base[i:i + 3500]
        mt = re.search(r'"expansion_token":"([^"]+)"', seg)
        mr = re.search(r'"replies_fields":\{[^}]*?"total_count":(\d+)', seg)
        if mt and mr and int(mr.group(1)) > 0:
            cand = (cid, mt.group(1), int(mr.group(1)))
            break
    if not cand:
        print("A) replies: no comment with replies on page 1 — skipped",
              flush=True)
        return
    cid, tok, want = cand
    print(f"A) replies: comment has {want} reply(ies) behind the fold",
          flush=True)
    for n in (-1, want + 10):
        body = g._graphql("Depth1CommentsListPaginationQuery",
                          FbGuest.DOC_REPLIES,
                          reply_vars(cid, tok, n), PAGE_URL)
        got = len(FbGuest.comment_ids_of(body)) if body else None
        print(f"   repliesAfterCount={n:<4} -> "
              f"{'NO RESPONSE' if got is None else f'{got} replies'}"
              f"  (want {want})", flush=True)


def test_noscript(g, url, label):
    """Does the permalink HTML carry comment bodies server-side rendered?"""
    try:
        FB_THROTTLE.wait()
        r = g._s.get(url, headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none", "Upgrade-Insecure-Requests": "1",
        }, timeout=45)
    except Exception as e:  # keep the probe alive on any transport error
        print(f"B) {label}: fetch failed ({e})", flush=True)
        return
    if r is None:
        print(f"B) {label}: NO RESPONSE", flush=True)
        return
    print(f"B) {label}: HTTP {r.status_code}", flush=True)
    html = r.text
    b64_comments = len(re.findall(r'"Y29tbWVudDox', html))
    selsearch = len(re.findall(r'"comment_id=\d+"', html))
    legacy = len(re.findall(r'"legacy_token":"\d+_\d+"', html))
    print(f"B) {label}: {len(html):,} bytes, "
          f"b64-comment-ids={b64_comments}, "
          f"legacy_tokens={legacy}, comment_links={selsearch}", flush=True)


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
        print("root page FAILED — aborting", flush=True)
        return
    print(f"root page: {len(FbGuest.comment_ids_of(base))} comments, "
          f"total_count={FbGuest.comment_total(base)}\n", flush=True)
    test_replies(g, base)

    print(flush=True)
    test_noscript(g, PAGE_URL, "plain permalink")
    test_noscript(g, PAGE_URL + "?_fb_noscript=1", "noscript permalink")


if __name__ == "__main__":
    main()
