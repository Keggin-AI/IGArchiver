"""LIVE end-to-end check of the reworked comment walk (real Facebook, real
archive data).

Runs the walk for three posts out of a COPY of the archive DB and reports how
many requests each one actually costs:

  A. a thread already fully stored  -> should be ONE request, no expansions
  B. a nearly-complete small thread -> should walk a page or two and stop
  C. the 503-comment reel (494 stored) -> the reply-expansion skips

Nothing is written to the real archive: the DB is copied to a temp dir first.
"""
import json
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from archivr import db, fb  # noqa: E402

SOURCE_ID = "fb:100069189880405"
PAGE_URL = "https://www.facebook.com/pslatlanta/"

# (label, post external id, stored, live)
CASES = [
    ("A already-complete thread", "1382872180695765", 21, 21),
    ("B nearly-complete thread ", "1377944794521837", 5, 7),
    ("C large incomplete reel  ", "1392342683082048", 494, 503),
]


def copy_db():
    """Consistent snapshot via SQLite's backup API — copying the files by hand
    misses whatever still lives in the WAL."""
    tmp = tempfile.mkdtemp(prefix="igarch_fb_live_")
    src = db.db_path("data", SOURCE_ID)
    os.makedirs(os.path.join(tmp, "db"), exist_ok=True)
    dst = db.db_path(tmp, SOURCE_ID)
    assert dst != src
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    s = sqlite3.connect(src)
    d = sqlite3.connect(dst)
    with d:
        s.backup(d)
    d.close()
    s.close()
    return tmp


def main():
    fb.FB_THROTTLE.set_delay(float(os.environ.get("FB_PROBE_DELAY", "3.0")))
    tmp = copy_db()
    conn = db.get_conn(tmp, SOURCE_ID)
    arch = fb.FacebookArchiver(tmp)

    calls = {}

    def counting(orig):
        def inner(name, doc_id, variables, referer, cancel=None, attempts=3):
            calls[name] = calls.get(name, 0) + 1
            return orig(name, doc_id, variables, referer, cancel, attempts)
        return inner

    archive_only = "--archive-only" in sys.argv
    for label, ext, stored, live in ([] if archive_only else CASES):
        pid = f"fb:{ext}"
        before = conn.execute("SELECT COUNT(*) n FROM comments WHERE post_id = ?",
                              (pid,)).fetchone()["n"]
        calls.clear()
        g = fb.FbGuest()
        g._graphql_retry = counting(g._graphql_retry)
        arch._guest_guest = lambda g=g: g
        before_req = sum(calls.values())
        try:
            new, complete, total = arch._guest_comment_walk_nodes(
                SOURCE_ID, pid, ext, ext, PAGE_URL, cancel=lambda: False)
        except fb.FbError as e:
            print(f"{label} {ext}: RATE LIMITED — {e}")
            continue
        after = conn.execute("SELECT COUNT(*) n FROM comments WHERE post_id = ?",
                             (pid,)).fetchone()["n"]
        print(f"{label} {ext}: requests={sum(calls.values())} {dict(calls)}")
        print(f"    stored {before} -> {after} ({new} new), live_total={total}, "
              f"complete={complete}, stored_vs_live={after}/{live}")

    # --- the production path: archive twice, the second pass must cost 0 ---
    print("\narchive path (media + comments), twice per post")
    for label, ext, _stored, _live in (CASES[0], CASES[2]):
        story = {
            "post_id": ext, "creation_time": 1787936394,
            "permalink_url": PAGE_URL,
            "feedback": {"id": fb.FbGuest._b64(f"feedback:{ext}")},
            "comet_sections": {"content": {"story": {
                "message": {"text": ""}, "wwwURL": PAGE_URL}}},
        }
        for attempt in (1, 2):
            calls.clear()
            g = fb.FbGuest()
            g._graphql_retry = counting(g._graphql_retry)
            arch._guest_guest = lambda g=g: g
            try:
                new = arch._guest_archive_post(SOURCE_ID, story, PAGE_URL,
                                               cancel=lambda: False)
            except fb.FbError as e:
                print(f"  {label} pass {attempt}: RATE LIMITED — {e}")
                break
            row = conn.execute("SELECT meta FROM posts WHERE id = ?",
                               (f"fb:{ext}",)).fetchone()
            meta = json.loads(row["meta"] or "{}")
            print(f"  {label} pass {attempt}: requests={sum(calls.values())} "
                  f"{dict(calls)} new={new} settled="
                  f"{meta.get('comments_complete')} total={meta.get('walk_total')}")


if __name__ == "__main__":
    main()
