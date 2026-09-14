"""Capture ONE comment-list response (2 requests) and analyze the per-comment
reply metadata, so the walk can skip reply-expansion requests it does not need.

Saves the raw body to probe_comment_body.json so the analysis can be re-run
offline without touching Facebook again.
"""
import os
import sys
import json
import re

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_THROTTLE  # noqa: E402

FEEDBACK_ID = "1392342683082048"
PAGE_URL = "https://www.facebook.com/reel/2489517154876738/"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "probe_comment_body.json")


def fetch() -> str:
    FB_THROTTLE.set_delay(3.0)          # be polite: the IP is currently hot
    g = FbGuest()
    g._warm(PAGE_URL)
    v = {
        "commentsIntentToken": FbGuest.INTENT_ALL_COMMENTS,
        "feedLocation": "POST_PERMALINK_DIALOG", "feedbackSource": 2,
        "focusCommentID": None, "scale": 1,
        "useDefaultActor": False, "id": FbGuest._b64("feedback:" + FEEDBACK_ID),
    }
    v.update(FbGuest.COMMENT_PV)
    body = g._graphql("CommentListComponentsRootQuery", FbGuest.DOC_COMMENTS,
                      v, PAGE_URL)
    return body or ""


def analyze(body: str) -> None:
    chunks = FbGuest.parse_stream(body)

    comments = {}

    def walk(o):
        if isinstance(o, dict):
            if o.get("__typename") == "Comment" and "body" in o:
                comments.setdefault(o.get("id"), o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    for c in chunks:
        walk(c.get("data") or {})

    print(f"\ncomment nodes: {len(comments)}")
    print(f"expansion_token occurrences: {body.count('expansion_token')}")
    print(f"comment base64 ids in body:  {len(FbGuest.comment_ids_of(body))}")

    # --- what keys does a Comment node expose? ---
    if comments:
        first = list(comments.values())[0]
        print("\nComment node keys:")
        for k in sorted(first):
            v = first[k]
            shown = json.dumps(v)[:90] if not isinstance(v, str) else v[:90]
            print(f"  {k} = {shown}")

    # --- any key anywhere mentioning replies / counts? ---
    print("\nkeys mentioning 'repl' or 'count' (path -> value):")
    seen = set()

    def scan(o, path):
        if isinstance(o, dict):
            for k, v in o.items():
                p = f"{path}.{k}"
                if ("repl" in k.lower() or "count" in k.lower()):
                    if p not in seen and not isinstance(v, (dict, list)):
                        seen.add(p)
                        print(f"  {p} = {json.dumps(v)[:80]}")
                scan(v, p)
        elif isinstance(o, list):
            for i, x in enumerate(o[:3]):
                scan(x, f"{path}[{i}]")

    for i, c in enumerate(chunks):
        scan(c.get("data") or {}, f"chunk{i}.data")

    # --- is the expansion token adjacent to every comment, or only some? ---
    print("\nexpansion token pairing (comment id -> token 2500 chars after):")
    for nid in FbGuest.comment_ids_of(body):
        i = body.find(f'"id":"{nid}"')
        tok = None
        if i >= 0:
            m = re.search(r'"expansion_token":"([^"]+)"', body[i:i + 2500])
            tok = m.group(1)[:32] + "..." if m else None
        dec = FbGuest.decode_comment_id(nid)
        print(f"  {str(dec)[:46]:48s} token={'yes' if tok else 'NO '} {tok or ''}")


if __name__ == "__main__":
    if os.path.exists(OUT) and "--refetch" not in sys.argv:
        body = json.load(open(OUT, encoding="utf-8"))["body"]
        print(f"using cached {OUT} ({len(body)} bytes) — pass --refetch to renew")
    else:
        body = fetch()
        if not body:
            print("no body returned (rate limited?) — nothing to analyze")
            raise SystemExit(1)
        json.dump({"body": body}, open(OUT, "w", encoding="utf-8"))
        print(f"saved {OUT} ({len(body)} bytes)")
    analyze(body)
