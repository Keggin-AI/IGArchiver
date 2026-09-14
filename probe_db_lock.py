"""Why concurrent Facebook comment workers hit "database is locked", and the fix.

Two scenarios:

A. **Leaked transaction.** A worker thread is interrupted mid-write — the job
   is cancelled, or the watchdog skips a stalled item — and the exception
   unwinds *between* an INSERT and the next conn.commit(). Python's sqlite3
   opened an implicit transaction for that INSERT, so the write lock stays
   held. Pool threads are reused, so the connection (and its lock) lives on
   and every other worker's writes fail. This is what silently lost comments.

B. **Fix.** With the connection in autocommit (isolation_level=None) every
   statement is its own transaction, so there is never an open one to leak,
   whatever happens to the thread.

Run: python probe_db_lock.py
"""
import os
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


def make_db(tmp):
    path = os.path.join(tmp, "t.db")
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE c (id INTEGER PRIMARY KEY, v TEXT)")
    c.commit()
    c.close()
    return path


def open_like_app(path, autocommit):
    """Mirror db._new_conn's pragmas. `autocommit` mirrors the fix."""
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=1500")   # short so the test is quick
    conn.execute("PRAGMA synchronous=NORMAL")
    if autocommit:
        conn.isolation_level = None
    return conn


def interrupted_worker(path, autocommit):
    """A pooled worker that dies mid-write: INSERT, then an exception before
    any commit/rollback — exactly what JobCancelled/WorkerSkipped does to
    _guest_comment_walk_nodes' ingest loop. The connection is deliberately
    kept open, as ThreadPoolExecutor keeps its threads."""
    conn = open_like_app(path, autocommit)
    conn.execute("INSERT INTO c (v) VALUES (?)", ("leaked",))
    try:
        raise RuntimeError("simulated cancel/watchdog unwind")
    except RuntimeError:
        pass                      # no rollback — the bug
    return conn                   # thread (and lock) lives on


def other_worker(path, autocommit, timeout_hint):
    conn = open_like_app(path, autocommit)
    t0 = time.time()
    try:
        conn.execute("INSERT INTO c (v) VALUES (?)", ("second",))
        return True, time.time() - t0, None
    except sqlite3.OperationalError as e:
        return False, time.time() - t0, str(e)
    finally:
        conn.close()


print("A. leaked transaction blocks every other writer")
tmp = tempfile.mkdtemp(prefix="igarch_lock_a_")
path = make_db(tmp)
leaked = interrupted_worker(path, autocommit=False)
ok, dur, err = other_worker(path, autocommit=False, timeout_hint=1.5)
check("an interrupted worker's open transaction is real",
      leaked.in_transaction)
check("the next worker is refused with 'database is locked'",
      (not ok) and "locked" in (err or ""), f"err={err} after {dur:.2f}s")
check("the refusal waits out busy_timeout first (not instant)",
      dur >= 1.4, f"waited {dur:.2f}s")

print("B. autocommit removes the leak entirely")
tmp = tempfile.mkdtemp(prefix="igarch_lock_b_")
path2 = make_db(tmp)
leaked2 = interrupted_worker(path2, autocommit=True)
ok2, dur2, err2 = other_worker(path2, autocommit=True, timeout_hint=1.5)
check("an interrupted worker holds no open transaction",
      not leaked2.in_transaction)
check("the next worker's write succeeds", ok2, f"err={err2}")
check("and it is fast (no 1.5s busy wait)", dur2 < 0.5, f"{dur2:.3f}s")

print("C. throughput with autocommit (WAL + synchronous=NORMAL)")
tmp = tempfile.mkdtemp(prefix="igarch_lock_c_")
path3 = make_db(tmp)
conns = [open_like_app(path3, autocommit=True) for _ in range(6)]
t0 = time.time()
for i in range(2000):
    conns[i % 6].execute("INSERT INTO c (v) VALUES (?)", (f"x{i}",))
dur3 = time.time() - t0
total = conns[0].execute("SELECT COUNT(*) AS n FROM c").fetchone()["n"]
check("2000 autocommit inserts across 6 connections all land",
      total == 2000, f"{total}/2000 in {dur3:.2f}s")
check("and stay fast enough for a comment walk",
      dur3 < 5.0, f"{dur3:.2f}s for 2000 inserts")

for c in conns:
    c.close()
leaked.close()
leaked2.close()

print("D. the real db module + real comment walk, interrupted mid-write")
from archivr import db  # noqa: E402

tmp = tempfile.mkdtemp(prefix="igarch_lock_d_")
sid = "fb:777"
c = db.get_conn(tmp, sid)
db.upsert_source(c, {
    "id": sid, "platform": "facebook", "external_id": "777",
    "username": "p", "name": "P", "profile_url": None,
    "profile_pic_url": None, "profile_pic_path": None,
    "profile_pic_sha256": None, "meta": "{}",
    "created_at": "2026-01-01T00:00:00+00:00",
    "last_refreshed": "2026-01-01T00:00:00+00:00",
})
db.upsert_post(c, {
    "id": "fb:9", "source_id": sid, "external_id": "9",
    "permalink": "https://www.facebook.com/9", "media_type": "text",
    "caption": "", "taken_at": None, "like_count": 0, "comment_count": 0,
    "share_count": 0, "view_count": None, "reactions": None, "tags": "[]",
    "meta": "{}", "first_archived_at": "2026-01-01T00:00:00+00:00",
    "last_refreshed": "2026-01-01T00:00:00+00:00",
})
db.close_all()

pool_conns = []


def pooled_worker(n):
    """What _guest_comment_walk_nodes does, cut short by a WorkerSkipped
    between the INSERTs and the commit — the cancel/watchdog path. The thread
    is deliberately kept alive, as ThreadPoolExecutor keeps its threads."""
    wc = db.get_conn(tmp, sid)
    pool_conns.append(wc)
    db.upsert_comment(wc, {
        "id": f"fb:x{n}", "post_id": "fb:9", "external_id": f"x{n}",
        "parent_external_id": None, "author_id": "fb:1", "author_name": "A",
        "author_username": None, "author_url": None, "text": "hi",
        "media_kind": None, "media_url": None, "media_path": None,
        "media_sha256": None, "created_at": None,
        "first_archived_at": "2026-01-01T00:00:00+00:00",
        "last_refreshed": "2026-01-01T00:00:00+00:00",
    })
    # cancelled here: no commit, no rollback, connection stays in the pool
    return wc


th = threading.Thread(target=pooled_worker, args=(1,))
th.start()
th.join()
still_held = pool_conns[0]
check("the interrupted worker left no open transaction",
      not still_held.in_transaction)

fresh = db.get_conn(tmp, sid)
t0 = time.time()
try:
    db.upsert_comment(fresh, {
        "id": "fb:y1", "post_id": "fb:9", "external_id": "y1",
        "parent_external_id": None, "author_id": "fb:1", "author_name": "B",
        "author_username": None, "author_url": None, "text": "later",
        "media_kind": None, "media_url": None, "media_path": None,
        "media_sha256": None, "created_at": None,
        "first_archived_at": "2026-01-01T00:00:00+00:00",
        "last_refreshed": "2026-01-01T00:00:00+00:00",
    })
    ok = True
    err = None
except Exception as e:
    ok, err = False, e
dur = time.time() - t0
check("another worker can still write (no 'database is locked')",
      ok, f"err={err}")
check("and it did not have to wait out a lock timeout", dur < 0.5,
      f"{dur:.3f}s")
total = fresh.execute("SELECT COUNT(*) AS n FROM comments").fetchone()["n"]
check("the interrupted worker's comment was still kept (autocommit)",
      total >= 2, f"rows={total}")
db.close_all()
for pc in pool_conns:
    try:
        pc.close()
    except Exception:
        pass

print()
if FAILS:
    print(f"{len(FAILS)} failure(s): " + "; ".join(FAILS))
    sys.exit(1)
print("all checks passed")
