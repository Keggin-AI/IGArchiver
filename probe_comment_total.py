"""Does `comments.total_count` include replies?

That single fact decides whether "stored >= total_count" is a safe way to
skip a comment walk. Two requests settle it: fetch the top-level pages and
compare `count` / `total_count` against the reply counts Facebook reports per
comment on each page.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest, FB_THROTTLE  # noqa: E402

FEEDBACK_ID = "1392342683082048"
PAGE_URL = "https://www.facebook.com/reel/2489517154876738/"


def fetch(after=None):
    v = {
        "commentsIntentToken": FbGuest.INTENT_ALL_COMMENTS,
        "feedLocation": "POST_PERMALINK_DIALOG", "feedbackSource": 2,
        "focusCommentID": None, "scale": 1,
        "useDefaultActor": False, "id": FbGuest._b64("feedback:" + FEEDBACK_ID),
    }
    if after is None:
        name, doc = "CommentListComponentsRootQuery", FbGuest.DOC_COMMENTS
    else:
        v.update({"commentsAfterCount": -1, "commentsAfterCursor": after,
                  "commentsBeforeCount": None, "commentsBeforeCursor": None,
                  "targetDialect": None})
        name, doc = ("CommentsListComponentsPaginationQuery",
                     FbGuest.DOC_COMMENTS_PAGE)
    v.update(FbGuest.COMMENT_PV)
    return FbGuest()._graphql(name, doc, v, PAGE_URL)


def report(label, body):
    if not body:
        print(f"{label}: NOTHING (rate limited?)")
        return None
    nodes = {}
    for c in FbGuest.parse_stream(body):
        stack = [c.get("data") or {}]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if (cur.get("__typename") == "Comment" and "body" in cur
                        and "author" in cur):
                    nodes.setdefault(cur.get("id"), cur)
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
    replies = [FbGuest.reply_count_of(n) or 0 for n in nodes.values()]
    print(f"{label}: {len(nodes)} comments, replies per comment {replies} "
          f"-> {sum(replies)} replies on this page")
    counts = set(re.findall(r'"comments":\{"count":(\d+),"total_count":(\d+)\}',
                            body))
    print(f"{label}: comments.count/total_count pairs seen: {sorted(counts)}")
    m = re.search(r'"end_cursor":"([^"]+)"', body)
    return m.group(1) if m else None


if __name__ == "__main__":
    FB_THROTTLE.set_delay(5.0)          # the IP is hot; be gentle
    body1 = fetch()
    cur = report("page 1", body1)
    if cur:
        report("page 2", fetch(cur))
