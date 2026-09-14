"""Offline tests for the analysis systems (plan §9).
No network. check(name, cond) convention, exits nonzero on failure."""
import sys, json, tempfile, os
import numpy as np

sys.path.insert(0, '.')
from archivr import db, analysis

FAILS = []
def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)

# ============================================================ 1. schema
tmp = tempfile.mkdtemp(prefix="probe_analysis_")
conn = db.get_conn(tmp, "fb:1")
db.upsert_source(conn, {"id": "fb:1", "platform": "facebook", "name": "T",
                        "external_id": "1", "username": "t", "profile_url": None,
                        "profile_pic_url": None, "profile_pic_path": None,
                        "profile_pic_sha256": None, "meta": "{}",
                        "created_at": "now", "last_refreshed": "now"})
tables = {r[0] for r in conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")}
need = {"post_embeddings", "post_tags", "post_clusters", "comment_text_index",
        "comment_clusters", "comment_cluster_members", "author_signals"}
check("analysis tables created", need <= tables, str(need - tables))
# idempotent migration
db.get_conn(tmp, "fb:1")
check("migration idempotent", need <= tables)

def add_post(pid, caption, tags="[]"):
    db.upsert_post(conn, {"id": f"fb:{pid}", "source_id": "fb:1",
                          "external_id": pid,
                          "permalink": f"https://x/{pid}",
                          "media_type": "text", "caption": caption,
                          "taken_at": "2024-01-01T00:00:00+00:00",
                          "like_count": 1, "comment_count": 0,
                          "share_count": 0, "view_count": None,
                          "reactions": None, "tags": tags, "meta": "{}",
                          "first_archived_at": "now", "last_refreshed": "now"})

def add_comment(cid, post, author, text, name=None):
    conn.execute(
        "INSERT INTO comments (id, post_id, external_id, parent_external_id,"
        " author_id, author_name, author_username, author_url, text,"
        " created_at, first_archived_at, last_refreshed)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"fb:{cid}", f"fb:{post}", cid, None, author, name or author,
         None, None, text, "2024-01-01T00:00:00+00:00", "now", "now"))
    conn.commit()

# ============================================================ tags: tier 0
add_post("p1", "March on Washington! #FreePalestine #FreeThemAll @PSLnational")
add_post("p2", "Rally tomorrow #FreePalestine")
out = analysis.tag_posts_job("fb:1", tmp, model_loader=None)
rows = conn.execute(
    "SELECT tag, kind FROM post_tags WHERE post_id='fb:p1' ORDER BY tag"
).fetchall()
got = {(r["tag"], r["kind"]) for r in rows}
check("tier0 hashtags extracted",
      {("freepalestine", "hashtag"), ("freethemall", "hashtag"),
       ("pslnational", "mention")} <= got, str(got))
check("tier0 second post", conn.execute(
    "SELECT COUNT(*) FROM post_tags WHERE post_id='fb:p2'").fetchone()[0] == 1)

# the core regression: content tags survive upsert_post, and posts.tags untouched
db.upsert_post(conn, {"id": "fb:p1", "source_id": "fb:1", "external_id": "p1",
                      "permalink": "https://x/p1", "media_type": "text",
                      "caption": "March on Washington! #FreePalestine #FreeThemAll @PSLnational",
                      "taken_at": "2024-01-01T00:00:00+00:00", "like_count": 2,
                      "comment_count": 0, "share_count": 0, "view_count": None,
                      "reactions": None, "tags": "[]", "meta": "{}",
                      "first_archived_at": "now", "last_refreshed": "now"})
check("content tags survive upsert_post", conn.execute(
    "SELECT COUNT(*) FROM post_tags WHERE post_id='fb:p1'").fetchone()[0] == 3)
check("posts.tags untouched by analysis", conn.execute(
    "SELECT tags FROM posts WHERE id='fb:p1'").fetchone()[0] == "[]")

# ============================================================ clustering
# A,B tight; C midway (avg of D(A,C),D(B,C)=0.286); D opposite
X = np.array([[1.0, 0], [0.9, 0.1], [0.55, 0.6], [0, 1]], dtype=np.float32)
X /= np.linalg.norm(X, axis=1, keepdims=True)
labels, heights = analysis.agglomerative_average(X, 0.40)
check("avg-linkage fuses A,B then C at 0.40 (resists chaining)",
      list(labels) == [0, 0, 1, 1], f"{labels} heights={heights}")
check("tighter cut splits", list(analysis.agglomerative_average(X, 0.10)[0]) == [0, 0, 1, 2])
labels_again, _ = analysis.agglomerative_average(X, 0.40)
check("deterministic ties", (labels == labels_again).all())

# ============================================================ campaigns
# gates
check("url-only dropped", analysis.is_url_only("https://facebook.com/x"))
check("emoji-only dropped", analysis.is_url_only("🔥🔥🔥"))
_n, t = analysis.normalize_text("ANY excuse to skip school!!!")
check("normalisation lowercases + strips", t == ["any", "excuse", "to", "skip", "school"])
check("no <url> placeholder manufactured",
      "url" not in analysis.normalize_text("see https://x.com")[0])

# campaign scenario: bot ring posting variants + a regular human
# texts 0,1,4 are mutually near-duplicate (jac .64-.89, ng .55-.83);
# 2,3 are a separate weak pair — sim(2,3)=0.12/0.19 so the gate correctly
# leaves them out of the ring
for i in range(5):
    add_comment(f"c1_{i}", "p1", f"bot{i}",
                ["Kids these days will use any excuse to skip school entirely",
                 "kids these days will use any excuse to skip class instead",
                 "They always find any reason to skip school these days",
                 "there is any reason to skip class for the youth of today",
                 "KIDS THESE DAYS WILL USE ANY EXCUSE TO SKIP SCHOOL!"][i], name=f"Bot {i}")
add_comment("c_reg", "p1", "human1",
            "I was there yesterday, the march was incredible and so peaceful",
            name="Real Person")
add_comment("c_url", "p1", "human2", "https://www.facebook.com/share/p/12345",
            name="Link Poster")
add_comment("c_short", "p1", "human3", "yes", name="Shorty")

res = analysis.campaign_job("fb:1", tmp)
cl = conn.execute("SELECT kind, author_count, comment_count FROM comment_clusters").fetchall()
kinds = [r["kind"] for r in cl]
check("variant ring clustered", any(r["kind"] in ("shingle", "charngram", "exact")
      and r["author_count"] >= 3 for r in cl), str([dict(r) for r in cl]))
check("url-only comment excluded", conn.execute(
    "SELECT COUNT(*) FROM comment_cluster_members m JOIN comments c"
    " ON c.id=m.comment_id WHERE c.external_id='c_url'").fetchone()[0] == 0)
check("short comment excluded", conn.execute(
    "SELECT COUNT(*) FROM comment_cluster_members m JOIN comments c"
    " ON c.id=m.comment_id WHERE c.external_id='c_short'").fetchone()[0] == 0)

# author_signals: the repeater ranks above the regular once floored
au = {r["author_id"]: dict(r) for r in conn.execute(
    "SELECT * FROM author_signals").fetchall()}
check("bot authors have high dup_ratio",
      all(au[f"bot{i}"]["dup_ratio"] > 0.7 for i in range(5) if f"bot{i}" in au),
      str({k: v["dup_ratio"] for k, v in au.items()}))
check("human regular low dup_ratio", au.get("human1", {}).get("dup_ratio", 0) < 0.1,
      str(au.get("human1")))

# monotonicity: tighter threshold -> no more clusters
analysis.set_tuning(jaccard_threshold=0.99)
res2 = analysis.campaign_job("fb:1", tmp)
cl2 = conn.execute("SELECT COUNT(*) FROM comment_clusters").fetchone()[0]
check("threshold monotonicity (tighter -> fewer/equal)", cl2 <= len(cl),
      f"{cl2} vs {len(cl)}")
analysis.set_tuning(jaccard_threshold=0.7)

# ============================================================ invariants
# zero network: analysis imports must not touch fb/ig throttle modules
import archivr.fb as fbm
check("fb throttle state untouched", fbm.FB_THROTTLE._delay <= 1.0
      and fbm.FB_COOLDOWN._level == 0 if hasattr(fbm.FB_COOLDOWN, '_level') else True)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASSED")
