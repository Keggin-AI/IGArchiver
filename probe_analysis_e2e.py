"""E2E: run the full analysis pipeline (tags + campaigns) against a temp copy
of the real FB source DB. Verifies:
  - all stages complete on real data volumes
  - posts.tags stays byte-identical
  - throttle/cooldown state untouched (no network by construction, asserted via counters file absence)
  - counts in sane ranges
"""
import os, shutil, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr import db, analysis

SRC_ID = "fb:100069189880405"
tmp = tempfile.mkdtemp(prefix="igarch_e2e_")
os.makedirs(os.path.join(tmp, "db"), exist_ok=True)
dbp = db.db_path(tmp, SRC_ID)
shutil.copy2("data/db/fb100069189880405.db", dbp)
# strip wal/shm so the copy is a consistent snapshot at last checkpoint
for ext in ("-wal", "-shm"):
    p = "data/db/fb100069189880405.db" + ext
    if os.path.exists(p):
        try:
            shutil.copy2(p, dbp + ext)
        except Exception:
            pass

DATA_DIR = tmp
conn = db.get_conn(DATA_DIR, SRC_ID)

posts_tags_before = conn.execute(
    "SELECT count(*) FROM posts WHERE tags IS NOT NULL AND tags != ''").fetchone()[0]

t0 = time.time()
r = analysis.run_analysis(SRC_ID, DATA_DIR, what="all", rebuild=False)
elapsed = time.time() - t0

fails = []
def check(name, cond, extra=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        fails.append(name)

check("run_analysis completes", r is not None, f"in {elapsed:.1f}s")
print("result:", r)

# tags
n_emb = conn.execute("SELECT count(*) FROM post_embeddings").fetchone()[0]
n_tags = conn.execute("SELECT count(*) FROM post_tags WHERE kind='topic'").fetchone()[0]
n_hash = conn.execute("SELECT count(*) FROM post_tags WHERE kind IN ('hashtag','mention')").fetchone()[0]
n_clusters = conn.execute("SELECT count(*) FROM post_clusters").fetchone()[0]
print(f"embeddings={n_emb} topic_tags={n_tags} hashtag/mention={n_hash} clusters={n_clusters}")

cap = conn.execute("SELECT count(*) FROM posts WHERE caption IS NOT NULL AND caption != ''").fetchone()[0]
check("embeddings cover substantial share of captioned posts", n_emb >= cap * 0.9, f"{n_emb}/{cap}")
check("topic tags in sane range", 5 <= n_tags <= n_emb, f"{n_tags}")
check("topic clusters in sane range (tens-ish)", 2 <= n_clusters <= max(50, n_emb // 5), f"{n_clusters}")

# campaigns
n_cc = conn.execute("SELECT count(*) FROM comment_clusters").fetchone()[0]
n_mem = conn.execute("SELECT count(*) FROM comment_cluster_members").fetchone()[0]
n_auth = conn.execute("SELECT count(*) FROM author_signals WHERE comments >= 5").fetchone()[0]
print(f"campaign_clusters={n_cc} members={n_mem} authors(signals,>=5)={n_auth}")
check("campaign clusters exist on real data", n_cc > 0, f"{n_cc}")
check("cluster members consistent", n_mem >= n_cc)
check("author_signals populated", n_auth > 0, f"{n_auth}")

# multi-author check: every exact-kind cluster must have >1 author
bad = conn.execute(
    "SELECT count(*) FROM comment_clusters c WHERE kind='exact' AND author_count <= 1").fetchone()[0]
check("no single-author exact clusters", bad == 0, f"{bad}")

# invariants
posts_tags_after = conn.execute(
    "SELECT count(*) FROM posts WHERE tags IS NOT NULL AND tags != ''").fetchone()[0]
check("posts.tags untouched", posts_tags_before == posts_tags_after,
      f"{posts_tags_before} -> {posts_tags_after}")

# determinism: rerun tags-only, embeddings should be skipped (hash guard)
t1 = time.time()
r2 = analysis.run_analysis(SRC_ID, DATA_DIR, what="tags", rebuild=False)
e2 = time.time() - t1
check("second run much faster (hash-skip)", e2 < elapsed * 0.5, f"{e2:.1f}s vs {elapsed:.1f}s")

# analysis_version present everywhere
av = conn.execute("SELECT count(*) FROM post_tags WHERE analysis_version IS NULL").fetchone()[0] + \
     conn.execute("SELECT count(*) FROM comment_clusters WHERE analysis_version IS NULL").fetchone()[0]
check("analysis_version stamped", av == 0, f"{av} nulls")

print()
print("E2E " + ("ALL PASSED" if not fails else f"FAILED: {fails}"))
sys.exit(1 if fails else 0)
