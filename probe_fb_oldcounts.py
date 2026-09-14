"""Probe: does the logged-out feed story carry a comment count for OLD posts?

Decides whether a comment sweep can ever discover comments on the 819 posts
sitting at `comment_count = 0`, or whether the count simply isn't in the feed
payload for posts that deep in the timeline.

Two requests: one warm GET, one feed page opened at a given time window.
Paced through the shared limiter so it queues behind the running job with the
archive rather than racing it.
"""
import json
import sys
import time

sys.path.insert(0, ".")
from archivr.fb import FbGuest, FB_THROTTLE  # noqa: E402

PAGE_URL = "https://www.facebook.com/pslatlanta/"
PAGE_ID = "100069189880405"

# windows to sample: recent, mid-2023, and deep 2021
WINDOWS = [
    ("live cursor", None),
    ("2023-06", int(time.mktime(time.strptime("2023-06-15", "%Y-%m-%d"))) + 43200),
    ("2021-06", int(time.mktime(time.strptime("2021-06-15", "%Y-%m-%d"))) + 43200),
]


def main() -> None:
    g = FbGuest()
    g._warm(PAGE_URL)
    for label, before in WINDOWS:
        print(f"\n=== {label} (beforeTime={before}) ===")
        n = 0
        for stories, nxt in g.feed_pages(PAGE_URL, PAGE_ID, max_pages=1,
                                         before=before):
            for st in stories:
                c = FbGuest.story_counts(st)
                pid = st.get("post_id") or FbGuest.decode_story_id(st.get("id") or "")
                print(f"  post {pid:>18}  counts={c}")
                n += 1
            print(f"  cursor: {'yes' if nxt else 'NO (chain end)'}")
        if not n:
            print("  no stories returned")
        FB_THROTTLE.wait()


if __name__ == "__main__":
    main()
