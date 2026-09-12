"""Media integrity verification.

On refresh, every media_files row that claims a local file is re-hashed and
compared against the stored sha256, and its presence on disk is checked.
Files that are missing, empty, or hash-mismatched are marked for re-download
by clearing their local_path (the archive loop then treats the post like any
failed download and re-fetches it). Verified files get their verified_at
timestamp bumped so checks can be skipped for a while afterwards.
"""

import hashlib
import logging
import os
import sqlite3

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

log = logging.getLogger("igarchive")

# How long a verified file is trusted before it's re-hashed (hours).
RECHECK_HOURS = 24 * 7

# Hashing is pure local I/O + CPU — far lighter than network calls, so this
# can run with much higher concurrency than the network-bound downloads.
HASH_WORKERS = 24

VERIFY_SQL = """
SELECT mf.id, mf.post_id, mf.local_path, mf.sha256, mf.verified_at
FROM media_files mf
JOIN posts p ON p.id = mf.post_id
WHERE mf.local_path IS NOT NULL
"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _verified_recently(verified_at):
    if not verified_at:
        return False
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(verified_at)
        return age.total_seconds() < RECHECK_HOURS * 3600
    except ValueError:
        return False


def _check_file(data_dir: str, local_path: str, stored_hash: str):
    """Returns (status, actual_hash) where status is 'ok' | 'missing' | 'corrupt'.
    Pure function over the filesystem — safe to run in any thread."""
    path = os.path.join(data_dir, local_path.replace("/", os.sep))
    try:
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            return "missing", None
        actual = _sha256(path)
    except OSError as e:
        log.warning("cannot read %s: %s", local_path, e)
        return "missing", None
    if stored_hash and actual != stored_hash:
        return "corrupt", actual
    return "ok", actual


def verify_source(conn: sqlite3.Connection, data_dir: str, source_id: str,
                  progress=None, total_steps: float = 0.0, base: float = 0.0):
    """Re-hash every local media file of a source. `conn` must be the
    source's own DB connection (per-source databases hold only that source's
    rows). Returns (ok_count, repaired_count) — repaired means missing/corrupt
    rows whose local_path was cleared so the next archive pass re-downloads
    them."""
    rows = conn.execute(VERIFY_SQL).fetchall()
    ok = repaired = 0
    if rows and all(_verified_recently(r["verified_at"]) for r in rows):
        # everything verified inside the recheck window — nothing to do
        return len(rows), 0

    _ensure_verified_at_column(conn)

    # Split into already-verified vs needs-hashing, then hash the pending
    # set in parallel (local disk work — much higher concurrency than network).
    pending = [r for r in rows if not _verified_recently(r["verified_at"])]
    ok = len(rows) - len(pending)
    if not pending:
        return ok, 0

    if progress and total_steps > 0:
        progress(base, f"Re-hashing {len(pending)} file(s)…")

    results = {}
    with ThreadPoolExecutor(max_workers=HASH_WORKERS) as pool:
        futures = {pool.submit(_check_file, data_dir, r["local_path"], r["sha256"]): r
                   for r in pending}
        for i, fut in enumerate(as_completed(futures)):
            r = futures[fut]
            results[r["id"]] = fut.result()
            if progress and total_steps > 0:
                progress(base + total_steps * (i + 1) / len(pending),
                         f"Re-hashing {i + 1}/{len(pending)} file(s)…")

    for r in pending:
        status, _ = results.get(r["id"], ("missing", None))
        if status == "ok":
            conn.execute(
                "UPDATE media_files SET verified_at = ? WHERE id = ?",
                (_utcnow(), r["id"]),
            )
            ok += 1
        else:
            if status == "corrupt":
                log.warning("hash mismatch for %s — will re-download", r["local_path"])
            else:
                log.warning("missing/empty media file %s — will re-download", r["local_path"])
            conn.execute(
                "UPDATE media_files SET local_path = NULL, sha256 = NULL, "
                "size_bytes = NULL, verified_at = NULL WHERE id = ?",
                (r["id"],),
            )
            repaired += 1

    conn.commit()
    return ok, repaired


_seen_columns = set()


def _ensure_verified_at_column(conn: sqlite3.Connection) -> None:
    """Add media_files.verified_at if this DB predates it (cheap, idempotent)."""
    name = id(conn)
    if name in _seen_columns:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(media_files)")}
    if "verified_at" not in cols:
        conn.execute("ALTER TABLE media_files ADD COLUMN verified_at TEXT")
        conn.commit()
    _seen_columns.add(name)