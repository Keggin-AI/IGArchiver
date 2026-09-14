"""olIGArchivist — local web app for archiving Instagram profiles and Facebook pages.

Run:
    .venv\\Scripts\\python app.py
then open http://127.0.0.1:5000 in a browser.

Everything (database, media files, sessions) lives under ./data.
"""

import json
import logging
import os
import threading

from flask import Flask, abort, jsonify, request, send_from_directory

from archivr import analysis, analysis_models, db, fb, ig, jobs

# The archivers log useful operational detail at INFO — which post was
# skipped as already complete, when the Facebook throttle slows itself down
# or probes back up, when a cooldown is restored after a restart. Nothing
# configured logging before, so every one of those lines was dropped and the
# only visible symptom of a throttled run was a progress bar that sat still.
# Own handler + propagate=False so this never interferes with werkzeug's own
# request logging.
_log = logging.getLogger("igarchive")
if not _log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S"))
    _log.addHandler(_h)
    _log.setLevel(logging.INFO)
    _log.propagate = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
STATIC_DIR = os.path.join(BASE_DIR, "static")
MEDIA_DIR = os.path.join(DATA_DIR, "media")

app = Flask(__name__, static_folder=None)

jobs_mgr = jobs.JobManager()

# One SQLite file per archived source (data/db/index.db + data/db/<id>.db);
# legacy single archive.db is migrated automatically on first connect.
_migration_note = db.migrate_legacy_if_needed(DATA_DIR)
if _migration_note:
    print(_migration_note)

ig_archiver = ig.InstagramArchiver(DATA_DIR)
fb_archiver = fb.FacebookArchiver(DATA_DIR)

POSTS_PER_PAGE = 60


# ============================== UI ==============================

@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/static/<path:filename>")
def static_files(filename):
    return send_from_directory(STATIC_DIR, filename)


@app.get("/media/<path:filename>")
def media_file(filename):
    return send_from_directory(MEDIA_DIR, filename)


# ============================== status ==============================

@app.get("/api/status")
def api_status():
    ig_info = {
        "logged_in": ig_archiver.is_logged_in(),
        "username": ig_archiver.session_user(),
    }
    fb_info = {"configured": fb_archiver.is_configured()}
    try:
        fb_info["me"] = fb_archiver.session_info()
    except Exception:
        fb_info["me"] = None
    return jsonify({"instagram": ig_info, "facebook": fb_info})


# ============================== credentials ==============================

@app.post("/api/ig/login")
def api_ig_login():
    body = request.get_json(silent=True) or {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if not username or not password:
        return jsonify({"error": "Username and password are required"}), 400
    try:
        user = ig_archiver.login(username, password)
    except ig.IgError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "username": user})


@app.post("/api/ig/logout")
def api_ig_logout():
    ig_archiver.logout()
    return jsonify({"ok": True, "username": None})


@app.post("/api/fb/token")
def api_fb_token():
    body = request.get_json(silent=True) or {}
    token = body.get("token") or ""
    try:
        result = fb_archiver.set_token(token)
    except fb.FbError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, **result})


@app.get("/api/fb/pages")
def api_fb_pages():
    if not fb_archiver.is_configured():
        return jsonify({"pages": []})
    try:
        pages = [{"id": p["id"], "name": p["name"],
                  "category": p.get("category")} for p in fb_archiver.my_pages()]
        return jsonify({"pages": pages})
    except fb.FbError as e:
        return jsonify({"error": str(e)}), 400


# ============================== jobs ==============================

def _fb_busy_response(platform: str):
    """Refuse a second concurrent Facebook job, or one started mid-cooldown.

    Facebook's logged-out limiter is one request budget per IP and its
    cooldown gate is process-wide, so a second job parks in the wait the first
    job armed — an archive started while a refresh sweep is mid-flight sits at
    "walking feed…" from its first second, which looks exactly like a hang.
    Answering with the reason is friendlier than a frozen progress bar.
    Returns a (response, status) tuple to return, or None to proceed.
    """
    if platform != "facebook":
        return None
    busy = jobs_mgr.running_platform("facebook")
    if busy:
        return jsonify({"error": (
            f"A Facebook job is already running — {busy.get('title')} "
            f"({busy.get('message')}). Facebook's rate limit is shared by "
            f"everything from this machine, so two jobs at once just park each "
            f"other. Cancel it or wait for it to finish.")}), 409
    try:
        from archivr.fb import FB_COOLDOWN
        left = int(FB_COOLDOWN.state().get("seconds_left") or 0)
    except Exception:
        left = 0
    if left > 30:
        return jsonify({"error": (
            f"Facebook is rate-limiting this IP — {left // 60}m"
            f" {left % 60:02d}s of cooldown left. Starting now would just park "
            f"the run in that wait; try again when it lifts.")}), 429
    return None


@app.post("/api/archive")
def api_archive():
    body = request.get_json(silent=True) or {}
    platform = (body.get("platform") or "").lower()
    identifier = (body.get("identifier") or "").strip()
    amount = int(body.get("amount") or 0)
    guest = bool(body.get("guest", False))

    if platform not in ("instagram", "facebook"):
        return jsonify({"error": "platform must be 'instagram' or 'facebook'"}), 400
    if not identifier:
        return jsonify({"error": "identifier is required"}), 400
    amount = max(0, min(amount, 100000))

    blocked = _fb_busy_response(platform)
    if blocked:
        return blocked

    if platform == "instagram":
        def run(progress, activity, cancel, gate=None):
            return ig_archiver.archive_user(identifier, amount, progress,
                                            guest=guest, activity=activity,
                                            cancel=cancel)
        title = f"Archive Instagram @{identifier}" + (" (guest)" if guest else "")
    else:
        def run(progress, activity, cancel, gate=None):
            return fb_archiver.archive_page(identifier, amount, progress,
                                            activity=activity, cancel=cancel,
                                            guest=guest)
        title = f"Archive Facebook page {identifier}" \
            + (" (guest)" if guest else "")

    jid = jobs_mgr.start_with_skip(title, run,
                                  meta={"platform": platform})
    return jsonify({"job_id": jid, "title": title})


@app.post("/api/refresh")
def api_refresh():
    body = request.get_json(silent=True) or {}
    source_id = (body.get("source_id") or "").strip()
    conn = db.get_conn(DATA_DIR, None)
    source = db.get_source(conn, source_id)
    if source is None:
        return jsonify({"error": "Source not found"}), 404
    # Optional selection: post ids to refresh. With "only": refresh just those
    # posts; with "exclude": refresh everything except them. Empty = all.
    only = body.get("only") or []
    exclude = body.get("exclude") or []

    blocked = _fb_busy_response(source["platform"])
    if blocked:
        return blocked

    if source["platform"] == "instagram":
        def run(progress, activity, cancel, gate=None):
            return ig_archiver.refresh_user(source_id, progress, activity=activity,
                                            cancel=cancel,
                                            only=only, exclude=exclude)
    else:
        def run(progress, activity, cancel, gate=None):
            return fb_archiver.refresh_page(source_id, progress, activity=activity,
                                            cancel=cancel,
                                            only=only, exclude=exclude)
    title = f"Refresh {source['name'] or source_id}"
    n = len(only) if only else None
    if only:
        title += f" ({len(only)} selected)"
    jid = jobs_mgr.start_with_skip(title, run,
                                  meta={"platform": source["platform"]})
    return jsonify({"job_id": jid, "title": title})


@app.post("/api/sources/<source_id>/repair-media")
def api_repair_media(source_id):
    """Re-fetch media for archived posts that hold no usable file.

    Refresh cannot reach these: it only hands the media step the newest posts
    the feed walk returns, so a post archived without media stays that way
    however often it is refreshed — and integrity.verify_source cannot see it
    either, since it only inspects rows that already exist. This is the
    explicit pass that walks the feed far enough back to re-fetch them.

    `max_posts` bounds the walk, for a first look before committing to the
    whole page. `only` restricts it to specific post ids.
    """
    conn = db.get_conn(DATA_DIR, None)
    source = db.get_source(conn, source_id)
    if source is None:
        return jsonify({"error": "Source not found"}), 404
    if source["platform"] != "facebook":
        return jsonify({"error": "Media repair is Facebook-only"}), 400
    blocked = _fb_busy_response(source["platform"])
    if blocked:
        return blocked
    body = request.get_json(silent=True) or {}
    try:
        max_posts = int(body.get("max_posts") or 0)
    except (TypeError, ValueError):
        max_posts = 0
    only = body.get("only") or []

    def run(progress, activity, cancel, gate=None):
        return fb_archiver.repair_media(source_id, progress,
                                        activity=activity, cancel=cancel,
                                        max_posts=max_posts, only=only)

    title = f"Repair media — {source['name'] or source_id}"
    if max_posts:
        title += f" (first {max_posts} posts)"
    jid = jobs_mgr.start_with_skip(title, run, meta={"platform": "facebook"})
    return jsonify({"job_id": jid, "title": title})


@app.get("/api/jobs/<jid>")
def api_job(jid):
    job = jobs_mgr.get(jid)
    if job is None:
        return jsonify({"error": "Job not found"}), 404
    payload = dict(job)
    # expose the FB rate-limit cooldown gate + the tuned shared request rate
    # so the UI can show why a job appears frozen (workers park in the gate
    # during cooldown) and that the pacing is self-tuning rather than stuck.
    # Only for Facebook jobs — these are process-wide, and showing "Facebook
    # pacing" on an Instagram archive would be nonsense.
    if (job.get("meta") or {}).get("platform") == "facebook":
        try:
            from archivr.fb import FB_COOLDOWN, FB_THROTTLE
            payload["fb_cooldown"] = FB_COOLDOWN.state()
            payload["fb_throttle"] = FB_THROTTLE.state()
        except Exception:
            pass
    return jsonify(payload)


@app.post("/api/jobs/<jid>/cancel")
def api_job_cancel(jid):
    if not jobs_mgr.cancel(jid):
        return jsonify({"error": "Job not found or not running"}), 404
    return jsonify({"ok": True})


@app.post("/api/jobs/<jid>/rerun")
def api_job_rerun(jid):
    """Re-archive the posts a finished job failed on or the watchdog
    auto-skipped (FB guest runs record failed/skipped post ids)."""
    job = jobs_mgr.get(jid)
    if job is None:
        return jsonify({"error": "Job not found"}), 404
    result = job.get("result") or {}
    failed = list(result.get("failed_posts") or [])
    skipped = jobs_mgr.skipped_items(jid)
    ids = sorted(set(failed)
                 | {str(s).replace("c", "", 1) if str(s).startswith("c") else str(s)
                    for s in skipped})
    # keep only fb post ids (skip records can carry c-prefixed comment-sweep ids)
    ids = [i for i in ids if i.isdigit()]
    if not ids:
        return jsonify({"error": "No failed posts recorded for this job"}), 400
    source_id = result.get("source_id")
    if not source_id:
        return jsonify({"error": "Job result has no source"}), 400

    def run(progress, activity, cancel, gate=None):
        return fb_archiver.rerun_failed(source_id, ids, progress,
                                        activity=activity, cancel=cancel)
    title = f"Rerun {len(ids)} failed post(s)"
    rid = jobs_mgr.start_with_skip(title, run, meta={"platform": "facebook"})
    return jsonify({"job_id": rid, "title": title, "posts": ids})


@app.post("/api/posts/<post_id>/refresh")
def api_post_refresh(post_id):
    """Refresh a single post: counts, media, comments."""
    # Post ids are platform-prefixed; map to its owner source via the index,
    # then let the archiver work inside that source's own DB.
    row = None
    for s in db.list_sources(DATA_DIR):
        sconn = db.get_conn(DATA_DIR, s["id"])
        r = sconn.execute(
            "SELECT id, source_id FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if r is not None:
            row = {"id": r["id"], "source_id": r["source_id"],
                   "platform": s["platform"]}
            break
    if row is None:
        return jsonify({"error": "Post not found"}), 404

    blocked = _fb_busy_response(row["platform"])
    if blocked:
        return blocked

    if row["platform"] == "instagram":
        pk = row["id"].split(":", 1)[1]

        def run(progress, activity, cancel):
            return ig_archiver.refresh_post(row["source_id"], pk, progress,
                                            activity=activity, cancel=cancel)
        title = f"Refresh post {post_id}"
    else:
        def run(progress, activity, cancel):
            return fb_archiver.refresh_post(row["source_id"], row["id"], progress,
                                            activity=activity, cancel=cancel)
        title = f"Refresh post {post_id}"
    jid = jobs_mgr.start(title, run, meta={"platform": row["platform"]})
    return jsonify({"job_id": jid, "title": title})


@app.get("/api/jobs")
def api_jobs():
    return jsonify({"jobs": jobs_mgr.list()})


# ============================== performance tuning ==============================

@app.get("/api/tuning")
def api_tuning_get():
    return jsonify({"tuning": ig.get_tuning(),
                    "info": ig.TUNING_INFO})


@app.post("/api/tuning")
def api_tuning_set():
    body = request.get_json(silent=True) or {}
    vals = body.get("tuning") or {}
    try:
        tuning = ig.set_tuning(**vals)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"tuning": tuning})


# ============================== archive data ==============================

@app.get("/api/sources")
def api_sources():
    iconn = db.get_conn(DATA_DIR, None)
    rows = iconn.execute(
        "SELECT * FROM sources ORDER BY created_at DESC").fetchall()
    out = []
    for s in rows:
        d = _row(s)
        sconn = db.get_conn(DATA_DIR, s["id"])
        d["post_count"] = sconn.execute(
            "SELECT COUNT(*) FROM posts WHERE source_id = ?", (s["id"],)
        ).fetchone()[0]
        d["comment_count"] = sconn.execute(
            """SELECT COUNT(*) FROM comments c JOIN posts p ON p.id = c.post_id
               WHERE p.source_id = ?""", (s["id"],)
        ).fetchone()[0]
        out.append(d)
    return jsonify({"sources": out})


@app.get("/api/tags")
def api_tags():
    """Distinct tags (co-authors, mentions) across a source's posts, with post
    counts — powers the dynamic filter dropdown. Tags are stored as a JSON
    array per post, so this is computed from all rows each call (cheap at
    local-archive scale)."""
    source_id = request.args.get("source", "")
    if not source_id:
        return jsonify({"error": "source is required"}), 400
    conn = db.get_conn(DATA_DIR, source_id)
    counts: dict = {}
    for (tags_json,) in conn.execute(
            "SELECT tags FROM posts WHERE source_id = ?", (source_id,)):
        try:
            tags = json.loads(tags_json or "[]")
        except Exception:
            continue
        seen = set()  # a post tagging the same account twice counts once
        for t in tags:
            u = (t or {}).get("username")
            if not u:
                continue
            key = u.lower()
            if key in seen:
                continue
            seen.add(key)
            if key not in counts:
                counts[key] = {"username": u, "name": t.get("name") or u,
                               "type": t.get("type") or "tag", "count": 0}
            counts[key]["count"] += 1
            if not counts[key]["name"]:
                counts[key]["name"] = u
    out = sorted(counts.values(), key=lambda t: (-t["count"], t["username"].lower()))
    return jsonify({"tags": out})


@app.get("/api/posts")
def api_posts():
    source_id = request.args.get("source", "")
    if not source_id:
        return jsonify({"error": "source is required"}), 400
    conn = db.get_conn(DATA_DIR, source_id)
    offset = int(request.args.get("offset", 0))
    limit = min(int(request.args.get("limit", POSTS_PER_PAGE)), 200)
    # sort: date (newest/oldest, default), or engagement (likes/comments),
    # each ascending or descending via the _asc suffix.
    sort = (request.args.get("sort") or "newest").strip()
    sort_asc = sort.endswith("_asc")
    if sort_asc:
        sort = sort[:-4]
    sort_map = {
        "newest":    ("p.taken_at", "DESC"),
        "oldest":    ("p.taken_at", "ASC"),
        "likes":     ("p.like_count", "DESC"),
        "comments":  ("p.comment_count", "DESC"),
    }
    if sort not in sort_map:
        sort = "newest"
    col, default_dir = sort_map[sort]
    order = "ASC" if sort_asc else default_dir
    # secondary sort keeps ordering stable for ties (equal counts)
    order_sql = f"{col} {order}, p.taken_at DESC"
    # tag filter: match posts whose tags JSON contains "username":"<tag>"
    tag = (request.args.get("tag") or "").strip().lower()
    tag_clause = ""
    params: list = [source_id]
    if tag:
        # LIKE with the quoted key/value keeps it exact even inside longer names
        tag_clause = "AND p.tags LIKE ?"
        params.append(f'%"username": "{tag}"%')
    # topic filter (offline analysis, independent of tagged-account tags):
    # match posts carrying a topic row with the exact tag value.
    topic = (request.args.get("topic") or "").strip()
    topic_clause = ""
    if topic:
        topic_clause = ("AND EXISTS (SELECT 1 FROM post_tags pt "
                        "WHERE pt.post_id = p.id AND pt.kind = 'topic' "
                        "AND pt.tag = ?)")
        params.append(topic)
    # date filters on taken_at (ISO UTC strings compare correctly as text):
    #   after=DATE    -> taken_at >= DATE  (00:00 that day)
    #   before=DATE   -> taken_at <  next day (exclusive of that day)
    #   on=DATE       -> exactly that day (overrides after/before)
    #   from/to       -> inclusive between, same as after/before with full dates
    def _day_clause(arg, op_ge: bool) -> str:
        return f"AND p.taken_at {'>=' if op_ge else '<'} ?"

    from datetime import datetime, timedelta

    def _next_day(d: str) -> str:
        try:
            dt = datetime.fromisoformat(d)
        except ValueError:
            return d
        return (dt + timedelta(days=1)).date().isoformat()

    date_clause = ""
    on = (request.args.get("on") or "").strip()
    if on:
        date_clause = "AND p.taken_at >= ? AND p.taken_at < ?"
        params += [on, _next_day(on)]
    else:
        after = (request.args.get("after") or "").strip()
        if after:
            date_clause += _day_clause(after, True)
            params.append(after)
        before = (request.args.get("before") or "").strip()
        if before:
            date_clause += _day_clause(before, False)
            params.append(_next_day(before))
    rows = conn.execute(
        """SELECT p.id, p.source_id, p.permalink, p.media_type, p.caption,
                  p.taken_at, p.like_count, p.comment_count, p.share_count,
                  p.view_count, p.first_archived_at, p.last_refreshed,
                  COALESCE(
                    (SELECT mf.local_path FROM media_files mf WHERE mf.post_id = p.id
                       AND mf.kind = 'image' ORDER BY mf.position LIMIT 1),
                    (SELECT mf.poster_path FROM media_files mf WHERE mf.post_id = p.id
                       AND mf.poster_path IS NOT NULL ORDER BY mf.position LIMIT 1),
                    (SELECT mf.local_path FROM media_files mf WHERE mf.post_id = p.id
                       ORDER BY mf.position LIMIT 1)
                  ) AS thumb_path,
                  (SELECT kind FROM media_files mf2 WHERE mf2.post_id = p.id
                    ORDER BY mf2.position LIMIT 1) AS thumb_kind,
                  COALESCE(
                    (SELECT mf3.source_url FROM media_files mf3 WHERE mf3.post_id = p.id
                       AND mf3.kind = 'image' ORDER BY mf3.position LIMIT 1),
                    (SELECT mf4.poster_url FROM media_files mf4 WHERE mf4.post_id = p.id
                       AND mf4.poster_url IS NOT NULL ORDER BY mf4.position LIMIT 1),
                    (SELECT mf5.source_url FROM media_files mf5 WHERE mf5.post_id = p.id
                       ORDER BY mf5.position LIMIT 1)
                  ) AS thumb_url
           FROM posts p WHERE p.source_id = ?""" + tag_clause + topic_clause + date_clause + f"""
           ORDER BY {order_sql} LIMIT ? OFFSET ?""",
        params + [limit, offset],
    ).fetchall()
    count_params = params + []
    total = conn.execute(
        f"SELECT COUNT(*) AS n FROM posts p WHERE p.source_id = ? {tag_clause} {topic_clause} {date_clause}",
        count_params,
    ).fetchone()["n"]
    return jsonify({
        "posts": [_row(r) for r in rows],
        "total": total,
    })


@app.get("/api/comments/search")
def api_comment_search():
    """Search comments in ONE archive. `source` is required: each source has
    its own database file, and a search is a per-archive question.

    `by=username` matches the commenter — the handle on Instagram, the display
    name on Facebook, since that is the only identifier the logged-out payload
    carries. `by=text` searches the comment body. `q` is the term.
    """
    q = (request.args.get("q") or "").strip()
    by = (request.args.get("by") or "username").strip()
    source = (request.args.get("source") or "").strip()
    offset = int(request.args.get("offset", 0))
    limit = min(int(request.args.get("limit", 50)), 200)
    author_id = (request.args.get("author_id") or "").strip() or None
    if not q and not author_id:
        return jsonify({"comments": [], "total": 0})
    if not source:
        return jsonify({"error": "Pick an archive to search — comment search "
                                 "runs against one archive at a time."}), 400

    def _where_for(platform, author_id=None):
        """Search clause + params for one source's comments.

        Instagram exposes a commenter handle, so matching `author_username`
        was enough there and is left exactly as it was. The logged-out
        Facebook payload carries no handle at all — validated 2026-09-13:
        0 of 68,586 comment rows had one — only a display name, so a Facebook
        name search silently matched nothing. Match the name for Facebook
        sources so "who commented" works there.
        """
        if author_id:
            # campaign review: all comments from one flagged account
            return "c.author_id = ?", [author_id]
        if by == "text":
            return "LOWER(c.text) LIKE ?", [f"%{q.lower()}%"]
        if (platform or "").lower() == "facebook":
            return ("(LOWER(c.author_username) LIKE ? "
                    "OR LOWER(c.author_name) LIKE ?)",
                    [f"%{q.lower()}%"] * 2)
        return "LOWER(c.author_username) LIKE ?", [f"%{q.lower()}%"]

    def _search_conn(sid):
        return db.get_conn(DATA_DIR, sid) if sid else None

    # rows, not dicts: sqlite3.Row has no .get(), so read the column directly
    def _platform(row):
        return (row["platform"] if "platform" in row.keys() else "") or ""

    src = db.get_source(db.get_conn(DATA_DIR, None), source)
    if src is None:
        return jsonify({"error": "Archive not found"}), 404

    # the search runs inside that archive's own database file
    conn = _search_conn(source)
    where, params = _where_for(_platform(src), author_id)
    rows = conn.execute(
        f"""SELECT c.*, p.permalink, p.taken_at AS post_taken_at,
                   p.caption AS post_caption, s.username AS source_username,
                   s.name AS source_name
            FROM comments c
            JOIN posts p ON p.id = c.post_id
            JOIN sources s ON s.id = p.source_id
            WHERE {where}
            ORDER BY c.created_at DESC
            LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()
    total = conn.execute(
        f"""SELECT COUNT(*) AS n FROM comments c
            JOIN posts p ON p.id = c.post_id
            WHERE {where}""",
        params,
    ).fetchone()["n"]
    return jsonify({"comments": [_row(r) for r in rows], "total": total,
                    "source": source,
                    "source_name": src["name"] or src["username"] or source})


@app.get("/api/posts/<post_id>")
def api_post(post_id):
    # Post ids are globally unique (platform-prefixed), but each source's DB
    # only knows its own posts — so scan per-source DBs for the owner, then
    # serve everything from that source's own DB file.
    owner = None
    for s in db.list_sources(DATA_DIR):
        sconn = db.get_conn(DATA_DIR, s["id"])
        r = sconn.execute(
            "SELECT source_id FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if r is not None:
            owner = {"source_id": r["source_id"], "name": s["name"],
                     "username": s["username"], "platform": s["platform"]}
            break
    if owner is None:
        abort(404)
    conn = db.get_conn(DATA_DIR, owner["source_id"])
    row = conn.execute(
        """SELECT p.*, ? AS source_name, ? AS source_username,
                  ? AS source_platform
           FROM posts p WHERE p.id = ?""",
        (owner["name"], owner["username"], owner["platform"], post_id),
    ).fetchone()
    media = conn.execute(
        "SELECT * FROM media_files WHERE post_id = ? ORDER BY position", (post_id,)
    ).fetchall()
    # Comments: optional date filters on created_at, same semantics as posts
    # (after/before/on). Sorting happens client-side so the UI can re-sort
    # without re-fetching.
    from datetime import datetime, timedelta

    def _next_day(d: str) -> str:
        try:
            dt = datetime.fromisoformat(d)
        except ValueError:
            return d
        return (dt + timedelta(days=1)).date().isoformat()

    cclause = ""
    cparams: list = [post_id]
    con = (request.args.get("con") or "").strip()
    if con:
        cclause = "AND created_at >= ? AND created_at < ?"
        cparams += [con, _next_day(con)]
    else:
        cafter = (request.args.get("cafter") or "").strip()
        if cafter:
            cclause += "AND created_at >= ?"
            cparams.append(cafter)
        cbefore = (request.args.get("cbefore") or "").strip()
        if cbefore:
            cclause += "AND created_at < ?"
            cparams.append(_next_day(cbefore))
    comments = conn.execute(
        f"""SELECT * FROM comments WHERE post_id = ? {cclause} ORDER BY
            (parent_external_id IS NOT NULL), created_at ASC""",
        cparams,
    ).fetchall()
    # bot/campaign flags per comment, computed from the analysis tables
    # (left-joined so an un-analysed archive behaves exactly as before)
    flags = {}
    try:
        for r in conn.execute(
                """SELECT m.comment_id, cc.kind FROM comment_cluster_members m
                   JOIN comment_clusters cc ON cc.id = m.cluster_id
                   WHERE m.comment_id IN (
                       SELECT id FROM comments WHERE post_id = ?)""",
                (post_id,)):
            flags[r["comment_id"]] = "campaign"
        flagged_authors = {r[0] for r in conn.execute(
            """SELECT DISTINCT m.author_id FROM comment_cluster_members m
               JOIN comments c ON c.id = m.comment_id
               WHERE c.post_id = ? AND m.author_id IS NOT NULL""",
            (post_id,))}
        # author-level flag: accounts the analysis judged suspicious on their
        # own behaviour (dup_ratio), regardless of cluster membership
        for r in conn.execute(
                """SELECT author_id FROM author_signals WHERE dup_ratio >= 0.5
                   AND author_id IN (SELECT DISTINCT author_id FROM comments
                                     WHERE post_id = ?)""",
                (post_id,)):
            flagged_authors.add(r[0])
    except Exception:
        flags, flagged_authors = {}, set()

    return jsonify({
        "post": _row(row),
        "media": [_row(m) for m in media],
        "comments": [_row(c) for c in comments],
        "bot_flags": flags,
        "flagged_authors": sorted(flagged_authors),
        "content_tags": _content_tags(conn, post_id),
    })


@app.delete("/api/sources/<source_id>")
def api_delete_source(source_id):
    """Remove a source: its per-source DB file is deleted entirely. Media
    files on disk are kept (the archive folder is the durable copy)."""
    if not db.source_exists(DATA_DIR, source_id):
        abort(404)
    db.delete_source(DATA_DIR, source_id)
    return jsonify({"ok": True})


def _content_tags(conn, post_id):
    """Derived content tags (hashtags/mentions/topics from offline analysis),
    separate from the tagged-account `tags` column refresh owns."""
    try:
        return [dict(r) for r in conn.execute(
            "SELECT tag, kind, label, score FROM post_tags "
            "WHERE post_id = ? ORDER BY kind, tag", (post_id,))]
    except Exception:
        return []


def _row(r):
    d = dict(r)
    for k in ("meta", "tags", "reactions"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d


# ============================== offline analysis ==============================

def _analysis_source(source_id):
    conn = db.get_conn(DATA_DIR, None)
    source = db.get_source(conn, source_id)
    if source is None:
        return None, None, None
    return conn, source, db.get_conn(DATA_DIR, source_id)


@app.post("/api/sources/<source_id>/analyze")
def api_analyze(source_id):
    """Start an offline analysis job. Body {"what": "tags"|"campaigns"|"all",
    "rebuild": bool}. CPU-only, zero network requests — deliberately NOT
    gated by the FB busy guard and never sets meta.platform, so it can run
    alongside archive/refresh jobs."""
    _conn, source, _sconn = _analysis_source(source_id)
    if source is None:
        return jsonify({"error": "Source not found"}), 404
    body = request.get_json(silent=True) or {}
    what = (body.get("what") or "all").strip()
    if what not in ("tags", "campaigns", "all"):
        return jsonify({"error": "what must be tags, campaigns, or all"}), 400
    rebuild = bool(body.get("rebuild"))

    def run(progress, activity, cancel, gate=None):
        return analysis.run_analysis(
            source_id, DATA_DIR, what=what, rebuild=rebuild,
            progress=progress, activity=activity, cancel=cancel)

    title = f"Analyze {source['name'] or source_id} — {what}"
    jid = jobs_mgr.start_with_skip(
        title, run, meta={"kind": "analysis", "source": source_id})
    return jsonify({"job_id": jid, "title": title})


@app.get("/api/analysis/tuning")
def api_analysis_tuning_get():
    return jsonify({"tuning": analysis.get_tuning(),
                    "info": analysis.TUNING_INFO})


@app.post("/api/analysis/tuning")
def api_analysis_tuning_set():
    body = request.get_json(silent=True) or {}
    vals = body.get("tuning") or {}
    try:
        tuning = analysis.set_tuning(**vals)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"tuning": tuning})


@app.get("/api/analysis/models")
def api_analysis_models():
    return jsonify({"models": analysis_models.model_status()})


@app.post("/api/analysis/models")
def api_analysis_models_fetch():
    """Explicit prefetch of model files — a visible step, not a surprise
    mid-job download. Runs synchronously; the files are ~110 MB."""
    try:
        result = analysis_models.ensure_models()
    except Exception as e:
        return jsonify({"error": f"Model download failed: {e}"}), 502
    return jsonify({"models": result})


@app.get("/api/sources/<source_id>/topics")
def api_topics(source_id):
    """Distinct topic tags with post counts, for the #topicFilter dropdown."""
    _c, source, sconn = _analysis_source(source_id)
    if source is None:
        return jsonify({"error": "Source not found"}), 404
    rows = sconn.execute(
        """SELECT t.tag, t.label, COUNT(*) AS n FROM post_tags t
           WHERE t.kind = 'topic' GROUP BY t.tag ORDER BY n DESC, t.tag""").fetchall()
    return jsonify({"topics": [dict(r) for r in rows]})


@app.get("/api/sources/<source_id>/clusters")
def api_clusters(source_id):
    """Campaign clusters: kind, size, representative text, member counts."""
    _c, source, sconn = _analysis_source(source_id)
    if source is None:
        return jsonify({"error": "Source not found"}), 404
    try:
        min_authors = int(request.args.get("min_authors", 2))
        limit = min(int(request.args.get("limit", 100)), 500)
    except ValueError:
        return jsonify({"error": "bad limit/min_authors"}), 400
    kind = (request.args.get("kind") or "").strip()
    clauses = ["author_count >= ?"]
    params = [min_authors]
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    rows = sconn.execute(
        f"""SELECT c.*, (SELECT COUNT(*) FROM comment_cluster_members m
                        WHERE m.cluster_id = c.id) AS members
           FROM comment_clusters c WHERE {' AND '.join(clauses)}
           ORDER BY c.author_count DESC, c.comment_count DESC
           LIMIT ?""", params + [limit]).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        # member comments inline (bounded): the panel shows who said what
        d["members"] = [dict(m) for m in sconn.execute(
            """SELECT cm.id, cm.text, cm.created_at, cm.author_id,
                      cm.author_name, cm.author_username, cm.post_id
               FROM comment_cluster_members m
               JOIN comments cm ON cm.id = m.comment_id
               WHERE m.cluster_id = ? ORDER BY cm.created_at LIMIT 100""",
            (r["id"],))]
        out.append(d)
    return jsonify({"clusters": out})


@app.get("/api/sources/<source_id>/authors")
def api_authors(source_id):
    """Author behavioural signals. min_comments is the volume floor that
    keeps dup_ratio ranking meaningful (plan §0.12)."""
    _c, source, sconn = _analysis_source(source_id)
    if source is None:
        return jsonify({"error": "Source not found"}), 404
    try:
        min_comments = max(1, int(request.args.get("min_comments", 5)))
        limit = min(int(request.args.get("limit", 100)), 1000)
    except ValueError:
        return jsonify({"error": "bad limit/min_comments"}), 400
    sort = (request.args.get("sort") or "dup_ratio").strip()
    if sort not in ("dup_ratio", "comments", "max_text_repeats"):
        sort = "dup_ratio"
    rows = sconn.execute(
        f"""SELECT * FROM author_signals WHERE comments >= ?
           ORDER BY {sort} DESC, comments DESC LIMIT ?""",
        (min_comments, limit)).fetchall()
    return jsonify({"authors": [dict(r) for r in rows]})


@app.get("/api/sources/<source_id>/flagged-comments")
def api_flagged_comments(source_id):
    """All comments archive-wide (this archive) judged bot/campaign:
    members of a cross-author cluster, or by a flagged author account."""
    _c, source, sconn = _analysis_source(source_id)
    if source is None:
        return jsonify({"error": "Source not found"}), 404
    try:
        offset = int(request.args.get("offset", 0))
        limit = min(int(request.args.get("limit", 50)), 200)
    except ValueError:
        return jsonify({"error": "bad limit"}), 400
    rows = sconn.execute(
        """SELECT c.*, m.cluster_id, cc.kind AS cluster_kind,
                  cc.representative, 'campaign' AS flag
           FROM comment_cluster_members m
           JOIN comments c ON c.id = m.comment_id
           JOIN comment_clusters cc ON cc.id = m.cluster_id
           WHERE c.post_id IN (SELECT id FROM posts)
           ORDER BY c.created_at DESC LIMIT ? OFFSET ?""",
        (limit, offset)).fetchall()
    total = sconn.execute(
        """SELECT COUNT(*) AS n FROM comment_cluster_members m
           JOIN comments c ON c.id = m.comment_id""").fetchone()["n"]
    return jsonify({"comments": [_row(r) for r in rows], "total": total})


@app.get("/api/authors/<path:author_id>/comments")
def api_author_comments(author_id):
    """Every comment by one author across the archive — the verification view
    for a flagged account ('83 comments, 2 unique texts')."""
    # author ids are like 'fb:123' / 'ig:456'; the owning source shares the prefix
    prefix = author_id.split(":")[0]
    platform_prefix = "fb" if prefix == "fb" else "ig"
    hits = []
    for s in db.list_sources(DATA_DIR):
        if not s["id"].startswith(platform_prefix + ":"):
            continue
        sconn = db.get_conn(DATA_DIR, s["id"])
        rows = sconn.execute(
            """SELECT c.*, ? AS source_id, ? AS source_name FROM comments c
               WHERE c.author_id = ? ORDER BY c.created_at DESC LIMIT 500""",
            (s["id"], s["name"], author_id)).fetchall()
        hits.extend(_row(r) for r in rows)
    hits.sort(key=lambda c: c.get("created_at") or "", reverse=True)
    return jsonify({"comments": hits[:500], "total": len(hits)})


def _prefetch_models():
    """Background model download at startup so the first Analyze click never
    blocks on a 110 MB fetch. Failure is silent — analysis still works via
    its own inline ensure_models() call."""
    try:
        status = analysis_models.ensure_models(DATA_DIR)
        missing = [f["file"] for f in status if not f["present"]]
        if missing:
            logging.warning("model prefetch incomplete: %s", missing)
        else:
            logging.info("analysis models ready")
    except Exception:
        logging.warning("model prefetch failed (will retry on first analysis)",
                        exc_info=True)


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    db.get_conn(DATA_DIR, None)  # create index schema up front
    threading.Thread(target=_prefetch_models, daemon=True).start()
    # Bind to all interfaces so phones/laptops on the same LAN can open the
    # archive too (e.g. http://<this-pc-ip>:5000). No auth: keep it LAN-only
    # and don't port-forward it to the internet.
    print("olIGArchivist running at http://127.0.0.1:5000 (LAN: http://<this-pc-ip>:5000)")
    app.run(host="0.0.0.0", port=5000, threaded=True, debug=False)