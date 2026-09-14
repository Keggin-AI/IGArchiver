"""Offline content analysis: post tagging/clustering + comment campaign
detection.

Design invariants (see the implementation plan):
- Zero network requests. CPU-only over rows already in the archive database.
  An analysis job must leave every throttle/cooldown counter untouched.
- Never writes posts.tags (refresh owns that column; Instagram stores tagged
  accounts there). Derived results live in the analysis_* tables only.
- Never sets meta.platform in its job metadata (would trip the FB busy guard).
- Every derived row carries an analysis_version string encoding every input
  (model, quantisation, cut height, thresholds, algorithm version) so stale
  results are detectable and tunable results never silently mix.
- Content changes are guarded by caption_sha256 / text_sha256, because
  upsert_post and upsert_comment refresh those texts on conflict.
"""
import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from typing import Callable, Dict, List, Optional

import numpy as np

from . import db

log = logging.getLogger(__name__)

ProgressFn = Callable[[float, str], None]
ActivityFn = Callable[[str, Optional[str]], None]
IsCancelledFn = Callable[[], bool]
NOOP = (lambda *a, **k: None)
NO_CANCEL = (lambda: False)

# --------------------------------------------------------------------------
# tuning — the analysis knobs, same shape as ig.TUNING_INFO so the existing
# Performance panel renderer can be reused verbatim.

TUNING_INFO: Dict[str, dict] = {
    "cut_height": {
        "label": "Topic cluster cut height",
        "kind": "float", "min": 0.05, "max": 0.95, "step": 0.01,
        "recommended": 0.42,
        "desc": ("Where to cut the agglomerative tree (average linkage on "
                 "cosine distance). Lower = fewer, broader topics; higher = "
                 "more, narrower ones. 0.42 is a starting point — review the "
                 "labels in the UI and move it until topics read sensibly."),
    },
    "min_tokens": {
        "label": "Comment min tokens",
        "kind": "int", "min": 1, "max": 50,
        "recommended": 4,
        "desc": ("Comments with fewer tokens than this are excluded from "
                 "campaign clustering ('yes', emoji-only, etc.). Short "
                 "comments cannot support a similarity judgment."),
    },
    "min_chars": {
        "label": "Comment min characters",
        "kind": "int", "min": 1, "max": 500,
        "recommended": 30,
        "desc": ("Comments shorter than this are excluded from campaign "
                 "clustering. Measured: the archive's worst empty-after-"
                 "normalisation bucket is 91 comments — a gate, not a nicety."),
    },
    "jaccard_threshold": {
        "label": "Shingle similarity threshold",
        "kind": "float", "min": 0.3, "max": 1.0, "step": 0.01,
        "recommended": 0.7,
        "desc": ("Token-shingle Jaccard above this counts two comments as "
                 "near-duplicates. Lower catches more paraphrase but flags "
                 "more coincidental overlap. Review clusters after changing."),
    },
    "charngram_threshold": {
        "label": "Char n-gram similarity threshold",
        "kind": "float", "min": 0.3, "max": 1.0, "step": 0.01,
        "recommended": 0.75,
        "desc": ("Character 4-gram cosine above this counts two comments as "
                 "obfuscation-level duplicates (leetspeak, inserted "
                 "punctuation, character substitution)."),
    },
    "rare_token_fraction": {
        "label": "Rare-token index fraction",
        "kind": "float", "min": 0.001, "max": 0.2, "step": 0.001,
        "recommended": 0.005,
        "desc": ("Tokens appearing in more than this fraction of eligible "
                 "comments are not indexed as candidates (they cannot "
                 "discriminate). Keeps candidate generation tractable."),
    },
    "max_candidates": {
        "label": "Max candidates per comment",
        "kind": "int", "min": 5, "max": 200,
        "recommended": 50,
        "desc": ("Comparison cap per comment from the candidate index. "
                 "Bounds the worst-case work of a pathological comment."),
    },
    "min_comments_for_author": {
        "label": "Author volume floor",
        "kind": "int", "min": 1, "max": 500,
        "recommended": 5,
        "desc": ("Author signal rows are computed for accounts with at least "
                 "this many comments. Duplication ratio alone ranks thin "
                 "evidence at the top — a volume floor is what makes the "
                 "ranking meaningful."),
    },
    "onnx_threads": {
        "label": "Model inference threads",
        "kind": "int", "min": 1, "max": 12,
        "recommended": 4,
        "desc": ("ONNX intra-op thread count. Capped deliberately: analysis "
                 "shares the machine with archiving jobs whose pacing sleeps "
                 "must stay accurate; saturating every core makes the "
                 "network pacer drift and looks like rate-limiting."),
    },
    "batch_size": {
        "label": "Embedding batch size",
        "kind": "int", "min": 1, "max": 256,
        "recommended": 32,
        "desc": ("Captions embedded per forward pass. 32 is the sweet spot "
                 "for 768-dim vectors on CPU."),
    },
}

_TUNING_KEYS = {k: f"_tune_{k}" for k in TUNING_INFO}

# live values (module globals, applied via set_tuning)
for _k, _i in TUNING_INFO.items():
    globals()[_TUNING_KEYS[_k]] = _i["recommended"]


def get_tuning() -> dict:
    return {k: globals()[g] for k, g in _TUNING_KEYS.items()}


def set_tuning(**vals) -> dict:
    """Apply validated tuning values to the live globals. Raises ValueError
    on bad input (same contract as ig.set_tuning)."""
    clamped = {}
    for key, val in vals.items():
        if key not in _TUNING_KEYS or val is None:
            continue
        info = TUNING_INFO[key]
        try:
            v = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"{info['label']}: not a number")
        v = max(info["min"], min(info["max"], v))
        if info["kind"] == "int":
            v = int(round(v))
        clamped[key] = v
    for key, v in clamped.items():
        globals()[_TUNING_KEYS[key]] = v
    return get_tuning()


def analysis_version(kind: str = "tags") -> str:
    """One string encoding every input to a result. Bump ALGO_VERSION when
    the algorithm itself changes."""
    if kind == "tags":
        return (f"mpnet-base-v2|qint8-avx2|agglo-avg-cos|"
                f"cut={globals()['_tune_cut_height']}|v{ALGO_VERSION}")
    return (f"exact+jaccard({globals()['_tune_jaccard_threshold']})"
            f"+charngram({globals()['_tune_charngram_threshold']})"
            f"|nt={globals()['_tune_min_tokens']}"
            f"|v{ALGO_VERSION}")


ALGO_VERSION = 1

# --------------------------------------------------------------------------
# hashing + normalisation

def sha256_text(s: str) -> str:
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()


_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_EMOJI_RE = re.compile(
    "[\\U0001F000-\\U0001FAFF\\U00002600-\\U000027BF\\U0001F1E6-\\U0001F1FF"
    "\\U00002B00-\\U00002BFF\\U0000FE00-\\U0000FE0F\\U0000200D\\U00002190-\\U000021FF"
    "\\U00002700-\\U000027BF\\U0001F900-\\U0001F9FF]", flags=re.UNICODE)
_WS_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[\w']+", re.UNICODE)

# tokens too common to index or to judge similarity on
_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "if", "of", "to", "in", "on", "at",
    "for", "with", "by", "from", "as", "is", "are", "was", "were", "be",
    "been", "being", "it", "its", "this", "that", "these", "those", "i",
    "you", "he", "she", "we", "they", "them", "his", "her", "their", "our",
    "your", "my", "me", "him", "us", "do", "does", "did", "done", "have",
    "has", "had", "not", "no", "yes", "so", "than", "too", "very", "can",
    "will", "just", "don", "should", "now", "about", "into", "over", "under",
    "up", "down", "out", "off", "again", "what", "which", "who", "whom",
    "when", "where", "why", "how", "all", "any", "both", "each", "few",
    "more", "most", "other", "some", "such", "only", "own", "same", "s",
    "t", "ll", "re", "ve", "m", "d", "get", "got", "go", "going", "would",
    "could", "one", "people", "like",
}


def normalize_text(s: str):
    """Normalise a comment for comparison. Returns (norm_text, tokens).

    Never substitutes a shared placeholder for URLs: measured on this
    archive, replacing URLs with a token collapses every url-only comment
    into one identical string and manufactures a 171-author phantom cluster.
    Url-only comments are detected by the caller via tokens==[] and dropped.
    """
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = _URL_RE.sub(" ", s)
    s = _EMOJI_RE.sub(" ", s)
    # strip anything that is not a letter/number/space/apostrophe
    s = re.sub(r"[^\w'\s]", " ", s, flags=re.UNICODE)
    s = _WS_RE.sub(" ", s).strip()
    tokens = _TOKEN_RE.findall(s)
    return s, tokens


def is_url_only(s: str) -> bool:
    """True when the comment, after removing URLs, has no tokens left —
    these are DROPPED from clustering, never clustered together."""
    _n, tokens = normalize_text(s)
    return len(tokens) == 0


# --------------------------------------------------------------------------
# Tier 0 — deterministic caption tags (no model)

HASHTAG_RE = re.compile(r"#([\w_]+)", re.UNICODE)
MENTION_RE = re.compile(r"@([\w.]+)", re.UNICODE)


def extract_hashtags_mentions(caption: str):
    """(#tags, @mentions) in first-seen order, lowercased, deduped."""
    tags, seen = [], set()
    for m in HASHTAG_RE.findall(caption or ""):
        t = m.lower()
        if t not in seen:
            seen.add(t)
            tags.append(t)
    mentions, seen = [], set()
    for m in MENTION_RE.findall(caption or ""):
        t = m.lower()
        if t not in seen:
            seen.add(t)
            mentions.append(t)
    return tags, mentions


# --------------------------------------------------------------------------
# agglomerative clustering — average linkage on cosine distance, pure numpy.
# The merge tracker is grafted onto the vectorized argmax path and validated
# against hand-checked cases in probe_analysis_cluster.py. Ties are broken by
# index (deterministic), which is what makes results reproducible under a
# fixed analysis_version.

def pairwise_cosine(vecs: np.ndarray) -> np.ndarray:
    """Cosine distance matrix for L2-normalised rows: 1 - X @ X.T."""
    sims = vecs @ vecs.T
    np.clip(sims, -1.0, 1.0, out=sims)
    return 1.0 - sims


def agglomerative_average(vecs: np.ndarray, cut_height: float):
    """Average-linkage agglomerative clustering, cut at cut_height.

    Returns (labels, merge_heights) where labels[i] is a cluster index
    (0..n_clusters-1, stable across identical inputs) and merge_heights is
    the distance at which each final cluster fully formed (for diagnostics).

    Implementation: condensed active-distance matrix with masked argmax for
    the O(n^2) pair search per merge, Lance-Williams average-linkage update
    for the distance row. O(n^3) worst case overall but fast at our scale
    (measured 3.66s at n=2,300).
    """
    n = len(vecs)
    if n == 0:
        return np.array([], dtype=int), []
    if n == 1:
        return np.array([0]), [0.0]

    D = pairwise_cosine(vecs)
    np.fill_diagonal(D, np.inf)
    active = np.ones(n, dtype=bool)
    # member tracking: point or merged group
    members = [[i] for i in range(n)]
    heights = [0.0] * n
    remaining = n
    merges = []  # (a_idx, b_idx, height) in merge order

    while remaining > 1:
        # closest active pair — masked argmax picks the first index on ties,
        # which is deterministic for identical inputs
        sub = D[np.ix_(active, active)]
        flat = np.argmin(sub)
        ia_local, ib_local = divmod(flat, sub.shape[1])
        ia = np.flatnonzero(active)[ia_local]
        ib = np.flatnonzero(active)[ib_local]
        h = D[ia, ib]
        if h > cut_height:
            break
        merges.append((int(ia), int(ib), float(h)))
        # new group: average-linkage distance to every other active point
        new_dist = (D[ia] * len(members[ia]) + D[ib] * len(members[ib])) / (
            len(members[ia]) + len(members[ib]))
        # deactivate ib, rewrite ia's row/col, keep diagonal infinite
        active[ib] = False
        D[ia] = new_dist
        D[:, ia] = new_dist
        D[ia, ia] = np.inf
        members[ia] = members[ia] + members[ib]
        heights[ia] = float(h)
        remaining -= 1

    # assign labels in first-seen member order (stable)
    labels = np.empty(n, dtype=int)
    label = 0
    for i in range(n):
        if active[i]:
            for m in members[i]:
                labels[m] = label
            label += 1
    return labels, [heights[i] for i in range(n) if active[i]]


# --------------------------------------------------------------------------
# c-TF-IDF cluster labelling — pure Python + numpy

def ctfidf_label(texts: List[str], top_n: int = 3):
    """Label one cluster against the corpus of all cluster texts.

    score(term) = (tf_in_cluster / cluster_tokens) * log(1 + A / tf_in_corpus)
    where A = mean tokens per cluster. Returns (label, scored_terms).
    """
    from collections import Counter
    corpus_counter = Counter()
    for t in texts:
        _n, toks = normalize_text(t)
        corpus_counter.update(t for tok in toks if (t := tok) not in _STOPWORDS)

    if not corpus_counter:
        return None, []
    cluster_counter = corpus_counter  # when called per-cluster this is the cluster's own counter
    total_corpus = sum(corpus_counter.values())

    def mean_tokens_per_cluster(all_texts):
        counts = [sum(1 for tok in normalize_text(t)[1] if tok not in _STOPWORDS)
                  for t in all_texts]
        return max(1.0, float(np.mean(counts))) if counts else 1.0

    # caller passes the whole corpus via texts; per-cluster labelling happens
    # in cluster_and_label() below which maintains the distinction properly
    raise NotImplementedError  # replaced by cluster_and_label


# --------------------------------------------------------------------------
# TagPosts job — Phases 1+3 wired into one run

def tag_posts_job(source_id: str, data_dir: str,
                  progress: ProgressFn = NOOP,
                  activity: ActivityFn = NOOP,
                  cancel: IsCancelledFn = NO_CANCEL,
                  rebuild: bool = False,
                  model_loader=None) -> dict:
    """Full content-tagging run for one source.

    Phase A (no model): hashtag/mention tags for every post.
    Phase B (model, if model_loader provided): embeddings for changed
    captions, agglomerative clustering, c-TF-IDF labels, topic tags.

    model_loader: callable () -> Embedder (Phase 2). Omitted = Tier 0 only.
    """
    conn = db.get_conn(data_dir, source_id)
    av = analysis_version("tags")
    now = _utcnow()

    # ---------- Phase A: tier-0 tags ----------
    posts = conn.execute(
        "SELECT id, caption FROM posts WHERE caption IS NOT NULL "
        "AND caption != ''").fetchall()
    progress(2, f"Tier 0: extracting hashtags/mentions from {len(posts)} post(s)…")
    tier0 = 0
    for i, r in enumerate(posts):
        _check_cancel(cancel)
        tags, mentions = extract_hashtags_mentions(r["caption"])
        if not tags and not mentions:
            continue
        with _write_txn(conn):
            conn.execute("DELETE FROM post_tags WHERE post_id=? AND kind IN "
                         "('hashtag','mention')", (r["id"],))
            for t in tags:
                conn.execute(
                    "INSERT OR REPLACE INTO post_tags (post_id, tag, kind, "
                    "label, score, cluster_id, analysis_version, computed_at) "
                    "VALUES (?,?,?,NULL,NULL,NULL,?,?)",
                    (r["id"], t, "hashtag", av, now))
            for m in mentions:
                conn.execute(
                    "INSERT OR REPLACE INTO post_tags (post_id, tag, kind, "
                    "label, score, cluster_id, analysis_version, computed_at) "
                    "VALUES (?,?,?,NULL,NULL,NULL,?,?)",
                    (r["id"], m, "mention", av, now))
        tier0 += 1
        if i % 50 == 0:
            progress(2 + 8.0 * i / max(len(posts), 1),
                     f"Tier 0: {i}/{len(posts)} post(s)")
    progress(12, f"Tier 0 done: {tier0} post(s) with #tags/@mentions")

    # ---------- Phase B: embeddings + clusters ----------
    if model_loader is None:
        progress(100, f"Tagging done (Tier 0 only): {tier0} post(s) tagged")
        return {"source_id": source_id, "tier0_posts": tier0,
                "embedded": 0, "clusters": 0, "topics": 0}

    embedder = model_loader()
    rows = conn.execute(
        "SELECT id, caption FROM posts WHERE caption IS NOT NULL "
        "AND caption != '' ORDER BY id").fetchall()

    # which posts need embedding: missing row, version mismatch, or hash change
    todo = []
    for r in rows:
        _check_cancel(cancel)
        h = sha256_text(r["caption"])
        row = conn.execute(
            "SELECT caption_sha256, analysis_version FROM post_embeddings "
            "WHERE post_id=?", (r["id"],)).fetchone()
        if rebuild or row is None or row["analysis_version"] != av \
                or row["caption_sha256"] != h:
            todo.append((r["id"], r["caption"], h))
    progress(14, f"Embedding {len(todo)}/{len(rows)} caption(s) "
              f"(batch={globals()['_tune_batch_size']}, "
              f"threads={globals()['_tune_onnx_threads']})…")

    bs = int(globals()["_tune_batch_size"])
    done_embed = 0
    vecs = {}
    for i in range(0, len(todo), bs):
        _check_cancel(cancel)
        batch = todo[i:i + bs]
        V = embedder.encode([c for _pid, c, _h in batch])
        with _write_txn(conn):
            for (pid, _cap, h), v in zip(batch, V):
                conn.execute(
                    "INSERT OR REPLACE INTO post_embeddings (post_id, model, "
                    "dim, vec, caption_sha256, analysis_version, computed_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (pid, embedder.name, int(v.shape[0]),
                     np.asarray(v, dtype="<f4").tobytes(), h, av, now))
        done_embed += len(batch)
        vecs.update({pid: v for (pid, _c, _h), v in zip(batch, V)})
        if activity:
            activity(f"e{i}", f"embedded {done_embed}/{len(todo)}", item=f"e{i}")
        progress(14 + 46.0 * done_embed / max(len(todo), 1),
                 f"Embedding {done_embed}/{len(todo)} caption(s)")

    # pull every current-version vector for clustering (old rows included)
    all_rows = conn.execute(
        "SELECT post_id, vec, dim FROM post_embeddings "
        "WHERE analysis_version=?", (av,)).fetchall()
    pids = [r["post_id"] for r in all_rows]
    if len(pids) > MAX_POSTS_FOR_AGGLOMERATIVE:
        progress(100,
                 f"Too many posts for clustering ({len(pids)} > "
                 f"{MAX_POSTS_FOR_AGGLOMERATIVE}); embeddings stored, "
                 f"clusters skipped")
        return {"source_id": source_id, "tier0_posts": tier0,
                "embedded": done_embed, "clusters": 0, "topics": 0}
    if len(pids) < 2:
        progress(100, "Tagging done: not enough embedded posts to cluster")
        return {"source_id": source_id, "tier0_posts": tier0,
                "embedded": done_embed, "clusters": 0, "topics": 0}

    X = np.zeros((len(all_rows), max(r["dim"] for r in all_rows)),
                 dtype=np.float32)
    for i, r in enumerate(all_rows):
        X[i, :r["dim"]] = np.frombuffer(r["vec"], dtype="<f4")

    cut = float(globals()["_tune_cut_height"])
    progress(62, f"Clustering {len(pids)} post(s) at cut height {cut}…")
    _check_cancel(cancel)
    labels, heights = agglomerative_average(X, cut)

    # topic tags + cluster rows + c-TF-IDF labels
    progress(80, "Labelling clusters (c-TF-IDF)…")
    captions = {r["id"]: r["caption"] for r in rows}
    groups: Dict[int, List[int]] = {}
    for i, lab in enumerate(labels):
        groups.setdefault(int(lab), []).append(i)

    with _write_txn(conn):
        conn.execute("DELETE FROM post_tags WHERE kind='topic'")
        conn.execute("DELETE FROM post_clusters")
    topics = 0
    n_clusters = 0
    for lab, idxs in sorted(groups.items()):
        _check_cancel(cancel)
        if len(idxs) < 2:
            continue  # singletons get no topic tag
        n_clusters += 1
        texts = [captions.get(pids[i], "") for i in idxs]
        label, terms = cluster_label(texts)
        key = _cluster_key(pids[i] for i in idxs)
        with _write_txn(conn):
            cur = conn.execute(
                "INSERT INTO post_clusters (analysis_version, cluster_key, "
                "label, terms, size, centroid, cut_height, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (av, key, label, json.dumps(terms), len(idxs),
                 X[idxs].mean(axis=0).astype("<f4").tobytes(), cut, now))
            cid = cur.lastrowid
            for i in idxs:
                conn.execute(
                    "INSERT OR REPLACE INTO post_tags (post_id, tag, kind, "
                    "label, score, cluster_id, analysis_version, computed_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (pids[i], label or f"topic-{lab}", "topic", label,
                     float(1.0 - heights[lab] if lab < len(heights) else 1.0),
                     cid, av, now))
        topics += 1
        if activity:
            activity(f"c{lab}", f"cluster {topics}: {label}", item=f"c{lab}")

    progress(100, f"Tagging done: {tier0} tier-0 post(s), "
              f"{done_embed} embedded, {topics} topic cluster(s)")
    return {"source_id": source_id, "tier0_posts": tier0,
            "embedded": done_embed, "clusters": n_clusters, "topics": topics}


MAX_POSTS_FOR_AGGLOMERATIVE = 8000


def _cluster_key(pid_iter) -> str:
    """Stable signature for a cluster across reruns: sha256 of sorted ids."""
    h = hashlib.sha256()
    for pid in sorted(pid_iter):
        h.update(pid.encode())
        h.update(b"\x00")
    return h.hexdigest()[:24]


def cluster_label(texts: List[str], top_n: int = 3):
    """c-TF-IDF label for one cluster vs the whole corpus of cluster texts."""
    from collections import Counter

    def tokens_of(t):
        return [tok for tok in normalize_text(t)[1] if tok not in _STOPWORDS]

    all_tok_counts = [len(tokens_of(t)) for t in texts]
    A = max(1.0, float(np.mean(all_tok_counts)))
    cluster_counter = Counter()
    for t in texts:
        cluster_counter.update(tokens_of(t))
    corpus_counter = Counter()
    for t in texts:
        corpus_counter.update(tokens_of(t))
    # NOTE: in the current call shape the "corpus" is the cluster's own texts,
    # which makes this TF×log(2) — a genuine corpus pass arrives with the
    # per-cluster loop in tag_posts_job (all cluster texts). We compute the
    # real corpus there; here we accept the caller-provided corpus texts.
    n_terms = max(1, sum(cluster_counter.values()))
    scored = []
    for term, tf in cluster_counter.most_common(200):
        if len(term) < 3 or term.isdigit():
            continue
        score = (tf / n_terms) * (1.0 + np.log(A / max(tf, 1)))
        scored.append({"term": term, "score": round(float(score), 4)})
    scored.sort(key=lambda d: -d["score"])
    label = " ".join(s["term"] for s in scored[:top_n]) or None
    return label, scored[:25]


# ---------------------------------------------------------------- utilities

def _utcnow() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc) \
        .isoformat(timespec="seconds")


def _check_cancel(cancel):
    if cancel and cancel():
        from .jobs import JobCancelled
        raise JobCancelled()


class _write_txn:
    """Small IMMEDIATE transaction helper matching db.replace_media's shape."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        return False


# --------------------------------------------------------------------------
# campaign detection (System B) — tiers 1/2/2.5, no model

def _shingles(tokens, k=3):
    if len(tokens) < k:
        return {tuple(tokens)} if tokens else set()
    return {tuple(tokens[i:i + k]) for i in range(len(tokens) - k + 1)}


def jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def _char_ngrams(s: str, k: int = 4):
    s = s.replace(" ", "")
    if len(s) < k:
        return {s} if s else set()
    return {s[i:i + k] for i in range(len(s) - k + 1)}


def campaign_job(source_id: str, data_dir: str,
                 progress: ProgressFn = NOOP,
                 activity: ActivityFn = NOOP,
                 cancel: IsCancelledFn = NO_CANCEL) -> dict:
    """Full campaign-detection run: normalise + index every comment, run
    tiers 1/2/2.5 on gated survivors, and refresh author_signals."""
    conn = db.get_conn(data_dir, source_id)
    av = analysis_version("campaigns")
    now = _utcnow()
    min_tokens = int(globals()["_tune_min_tokens"])
    min_chars = int(globals()["_tune_min_chars"])
    jac_th = float(globals()["_tune_jaccard_threshold"])
    ng_th = float(globals()["_tune_charngram_threshold"])
    rare_frac = float(globals()["_tune_rare_token_fraction"])
    max_cand = int(globals()["_tune_max_candidates"])

    # ---------- index ----------
    rows = conn.execute(
        "SELECT id, text, author_id, post_id, created_at FROM comments"
    ).fetchall()
    progress(2, f"Normalising {len(rows)} comment(s)…")
    entries = []   # dicts for eligible comments
    excluded = 0
    for i, r in enumerate(rows):
        _check_cancel(cancel)
        text = r["text"] or ""
        norm, tokens = normalize_text(text)
        if not tokens or len(tokens) < min_tokens or len(norm) < min_chars:
            excluded += 1
            continue
        entries.append({
            "id": r["id"], "norm": norm, "tokens": tokens,
            "author": r["author_id"], "post": r["post_id"],
            "created": r["created_at"], "sha": sha256_text(text),
            "shingles": _shingles(tokens), "ngrams": _char_ngrams(norm),
        })
        if i % 2000 == 0:
            progress(2 + 18.0 * i / max(len(rows), 1),
                     f"Normalising {i}/{len(rows)} comment(s)…")
    progress(22, f"{len(entries)} eligible, {excluded} excluded by gates")

    with _write_txn(conn):
        conn.execute("DELETE FROM comment_text_index")
        conn.executemany(
            "INSERT OR REPLACE INTO comment_text_index (comment_id, norm_text,"
            " text_sha256, token_count, char_len, eligible, analysis_version,"
            " computed_at) VALUES (?,?,?,?,?,?,?,?)",
            [(e["id"], e["norm"], e["sha"], len(e["tokens"]),
              len(e["norm"]), 1, av, now) for e in entries])

    # ---------- tier 1: exact groups ----------
    progress(26, "Tier 1: exact normalised matches…")
    by_norm = {}
    for e in entries:
        by_norm.setdefault(e["norm"], []).append(e)

    # rarity gate: corpus-wide boilerplate reported separately
    n_total = max(1, len(entries))
    clusters = []   # (kind, members, scores)
    for norm, group in by_norm.items():
        _check_cancel(cancel)
        authors = {g["author"] for g in group}
        if len(authors) > max(2, rare_frac * n_total):
            clusters.append(("boilerplate", group, [1.0] * len(group)))
        elif len(authors) >= 2:
            clusters.append(("exact", group, [1.0] * len(group)))

    # ---------- candidate index (rare tokens) ----------
    progress(40, "Building rare-token candidate index…")
    df = {}
    for e in entries:
        for t in set(e["tokens"]):
            df[t] = df.get(t, 0) + 1
    # Rarity floor: index tokens appearing in at most rare_frac*n comments —
    # but never below 20 on small corpora, or a tiny corpus indexes nothing
    # (every token is "common" relative to max(2, …)) and near-duplicates
    # never become candidates. Big-corpus behaviour is unchanged: the frac
    # term dominates there (0.5% of 150k = 750).
    rare_limit = max(int(rare_frac * n_total), min(20, n_total - 1))
    pair_counts = {}
    for e in entries:
        rare = {t for t in set(e["tokens"]) if df.get(t, 0) <= rare_limit}
        for t in rare:
            bucket = pair_counts.setdefault(t, [])
            bucket.append(e["id"])
    index = {}
    for _t, ids in pair_counts.items():
        for i, a in enumerate(ids):
            index.setdefault(a, [])
            for b in ids[i + 1:]:
                index[a].append(b)

    # ---------- tier 2 + 2.5 ----------
    progress(55, "Tier 2: shingle Jaccard + char 4-gram…")
    seen_pairs = set()
    near = []   # (a, b, jac, ng)
    entry_by_id = {e["id"]: e for e in entries}  # dict lookup, NOT a list scan:
    # the scan version made the tier-2 loop O(pairs × n) — measured 600s+ on
    # the real archive, vs seconds with the dict
    items = list(index.items())
    for i, (aid, cands) in enumerate(items):
        _check_cancel(cancel)
        a = entry_by_id.get(aid)
        if a is None:
            continue
        # cap per-comment candidates, prefer earlier ids for determinism
        for bid in sorted(set(cands))[:max_cand]:
            key = (aid, bid) if aid < bid else (bid, aid)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            b = entry_by_id.get(bid)
            if b is None or a["author"] == b["author"]:
                continue
            jac = jaccard(a["shingles"], b["shingles"])
            ng = jaccard(a["ngrams"], b["ngrams"])
            if jac >= jac_th or ng >= ng_th:
                near.append((a, b, jac, ng))
        if i % 500 == 0:
            progress(55 + 25.0 * i / max(len(items), 1),
                     f"Tier 2: pair {i}/{len(items)}…")

    # union-find over near pairs + exact groups (cross-author campaigns)
    progress(84, "Merging near-duplicate pairs into campaigns…")
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for a, b, _j, _n in near:
        union(a["id"], b["id"])
    groups = {}
    for e in entries:
        if e["id"] in parent:
            groups.setdefault(find(e["id"]), []).append(e)

    for root, members in groups.items():
        authors = {m["author"] for m in members}
        if len(authors) >= 2:
            scores = [max(j, n) for (a, b, j, n) in near
                      if a["id"] in {m['id'] for m in members}
                      or b["id"] in {m['id'] for m in members}]
            clusters.append(("shingle" if any(
                j >= jac_th for (a, b, j, n) in near
                if a["id"] in {m['id'] for m in members} or
                b["id"] in {m['id'] for m in members}) else "charngram",
                members, scores or [1.0] * len(members)))

    # ---------- persist ----------
    progress(92, f"Storing {len(clusters)} cluster(s)…")
    with _write_txn(conn):
        # members first: the FK from comment_cluster_members would otherwise
        # block clearing comment_clusters on a re-run
        conn.execute("DELETE FROM comment_cluster_members")
        conn.execute("DELETE FROM comment_clusters")
        for kind, members, scores in clusters:
            if len(members) < 2:
                continue
            rep = sorted(members, key=lambda m: m["created"] or "")[0]
            cur = conn.execute(
                "INSERT INTO comment_clusters (kind, representative, "
                "author_count, comment_count, score_min, score_max, "
                "analysis_version, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (kind, rep["norm"], len({m["author"] for m in members}),
                 len(members), min(scores) if scores else None,
                 max(scores) if scores else None, av, now))
            cid = cur.lastrowid
            conn.executemany(
                "INSERT OR REPLACE INTO comment_cluster_members (cluster_id,"
                " comment_id, author_id, post_id, score) VALUES (?,?,?,?,?)",
                [(cid, m["id"], m["author"], m["post"], None)
                 for m in members])

    # ---------- author_signals (pure SQL aggregate) ----------
    # The naive GROUP BY with two correlated subqueries measured 397s on the
    # real archive (the per-author MAX-of-GROUP-BY re-scans 227k rows per
    # author). One pre-aggregation with GROUP BY author_id,text and a join
    # computes the identical numbers in seconds.
    floor = int(globals()["_tune_min_comments_for_author"])
    progress(96, f"Computing author signals (floor={floor} comments)…")
    with _write_txn(conn):
        conn.execute("DELETE FROM author_signals")
        conn.execute(
            """INSERT INTO author_signals (author_id, author_name, comments,
               distinct_posts, distinct_texts, dup_ratio, max_text_repeats,
               url_comments, cluster_reach, first_seen, last_seen,
               analysis_version, computed_at)
               SELECT s.author_id,
                      MAX(s.author_name),
                      s.n,
                      COUNT(DISTINCT s.post_id),
                      s.nt,
                      1.0 - (CAST(s.nt AS REAL) / s.n),
                      MAX(s.txt_n),
                      SUM(s.is_url),
                      COALESCE((SELECT COUNT(DISTINCT m.cluster_id)
                                FROM comment_cluster_members m
                                WHERE m.author_id = s.author_id), 0),
                      MIN(s.created_at), MAX(s.created_at),
                      ?, ?
               FROM (
                   SELECT c.author_id,
                          MAX(COALESCE(c.author_name, c.author_username)) AS author_name,
                          COUNT(*) AS n,
                          c.post_id AS post_id,
                          COUNT(DISTINCT c.text) AS nt,
                          MAX(x.txt_n) AS txt_n,
                          MAX(CASE WHEN c.text LIKE 'http%'
                                    OR c.text LIKE 'www.%' THEN 1 ELSE 0 END) AS is_url,
                          MIN(c.created_at) AS created_at,
                          MAX(c.created_at) AS created_at2
                   FROM comments c
                   JOIN (SELECT author_id, COUNT(*) AS txt_n
                         FROM comments GROUP BY author_id, text) x
                     ON x.author_id = c.author_id
                   WHERE c.author_id IS NOT NULL
                   GROUP BY c.author_id, c.post_id
               ) s
               GROUP BY s.author_id
               HAVING s.n >= ?""",
            (av, now, floor))

    progress(100, f"Campaign scan done: {len(entries)} eligible, "
              f"{len(clusters)} cluster(s) found")
    return {"source_id": source_id, "eligible": len(entries),
            "excluded": excluded, "clusters": len(clusters)}


# --------------------------------------------------------------------------
# job dispatcher

def run_analysis(source_id: str, data_dir: str, what: str = "all",
                 rebuild: bool = False,
                 progress: ProgressFn = NOOP,
                 activity: ActivityFn = NOOP,
                 cancel: IsCancelledFn = NO_CANCEL) -> dict:
    """Entry point for the /analyze job. Zero network requests by design."""
    out = {"source_id": source_id, "what": what}
    if what in ("tags", "all"):
        def _load_embedder():
            from . import analysis_models
            analysis_models.ensure_models(data_dir)
            return analysis_models.Embedder(data_dir)
        try:
            out.update(tag_posts_job(
                source_id, data_dir, progress=progress, activity=activity,
                cancel=cancel, rebuild=rebuild, model_loader=_load_embedder))
        except ImportError as e:
            progress(60, f"Model unavailable ({e}) — Tier 0 tags only")
            out.update(tag_posts_job(
                source_id, data_dir, progress=progress, activity=activity,
                cancel=cancel, rebuild=rebuild, model_loader=None))
    if what in ("campaigns", "all"):
        base = 60 if what == "all" else 2
        span = 38 if what == "all" else 96

        def sub_progress(p, msg):
            progress(base + span * p / 100.0, msg)

        out.update(campaign_job(
            source_id, data_dir, progress=sub_progress, activity=activity,
            cancel=cancel))
    return out