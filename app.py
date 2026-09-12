"""olIGArchivist — local web app for archiving Instagram profiles and Facebook pages.

Run:
    .venv\\Scripts\\python app.py
then open http://127.0.0.1:5000 in a browser.

Everything (database, media files, sessions) lives under ./data.
"""

import json
import os

from flask import Flask, abort, jsonify, request, send_from_directory

from archivr import db, fb, ig, jobs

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

    if platform == "instagram":
        def run(progress, activity, cancel):
            return ig_archiver.archive_user(identifier, amount, progress,
                                            guest=guest, activity=activity,
                                            cancel=cancel)
        title = f"Archive Instagram @{identifier}" + (" (guest)" if guest else "")
    else:
        def run(progress, activity, cancel):
            return fb_archiver.archive_page(identifier, amount, progress,
                                            activity=activity, cancel=cancel)
        title = f"Archive Facebook page {identifier}"

    jid = jobs_mgr.start(title, run)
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

    if source["platform"] == "instagram":
        def run(progress, activity, cancel):
            return ig_archiver.refresh_user(source_id, progress, activity=activity,
                                            cancel=cancel,
                                            only=only, exclude=exclude)
    else:
        def run(progress, activity, cancel):
            return fb_archiver.refresh_page(source_id, progress, activity=activity,
                                            cancel=cancel)
    title = f"Refresh {source['name'] or source_id}"
    n = len(only) if only else None
    if only:
        title += f" ({len(only)} selected)"
    jid = jobs_mgr.start(title, run)
    return jsonify({"job_id": jid, "title": title})


@app.get("/api/jobs/<jid>")
def api_job(jid):
    job = jobs_mgr.get(jid)
    if job is None:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.post("/api/jobs/<jid>/cancel")
def api_job_cancel(jid):
    if not jobs_mgr.cancel(jid):
        return jsonify({"error": "Job not found or not running"}), 404
    return jsonify({"ok": True})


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
    jid = jobs_mgr.start(title, run)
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
           FROM posts p WHERE p.source_id = ?""" + tag_clause + date_clause + f"""
           ORDER BY {order_sql} LIMIT ? OFFSET ?""",
        params + [limit, offset],
    ).fetchall()
    count_params = params + []
    total = conn.execute(
        f"SELECT COUNT(*) AS n FROM posts p WHERE p.source_id = ? {tag_clause} {date_clause}",
        count_params,
    ).fetchone()["n"]
    return jsonify({
        "posts": [_row(r) for r in rows],
        "total": total,
    })


@app.get("/api/comments/search")
def api_comment_search():
    """Search comments across the whole archive. by=username matches the
    commenter's handle; by=text searches comment body; q is the term."""
    q = (request.args.get("q") or "").strip()
    by = (request.args.get("by") or "username").strip()
    source = (request.args.get("source") or "").strip()
    offset = int(request.args.get("offset", 0))
    limit = min(int(request.args.get("limit", 50)), 200)
    if not q:
        return jsonify({"comments": [], "total": 0})
    if by == "username":
        where, param = "LOWER(c.author_username) LIKE ?", f"%{q.lower()}%"
    else:
        where, param = "LOWER(c.text) LIKE ?", f"%{q.lower()}%"

    def _search_conn(sid):
        return db.get_conn(DATA_DIR, sid) if sid else None

    if source:
        # single-source search runs inside that source's own DB
        conn = _search_conn(source)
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
            [param, limit, offset],
        ).fetchall()
        total = conn.execute(
            f"""SELECT COUNT(*) AS n FROM comments c
                JOIN posts p ON p.id = c.post_id
                WHERE {where}""",
            (param,),
        ).fetchone()["n"]
    else:
        # global search: query every source DB and merge results
        hits = []
        total = 0
        for s in db.list_sources(DATA_DIR):
            sconn = _search_conn(s["id"])
            total += sconn.execute(
                f"""SELECT COUNT(*) AS n FROM comments c
                    JOIN posts p ON p.id = c.post_id
                    WHERE {where}""",
                (param,),
            ).fetchone()["n"]
            for r in sconn.execute(
                f"""SELECT c.*, p.permalink, p.taken_at AS post_taken_at,
                           p.caption AS post_caption, s.username AS source_username,
                           s.name AS source_name
                    FROM comments c
                    JOIN posts p ON p.id = c.post_id
                    JOIN sources s ON s.id = p.source_id
                    WHERE {where}
                    ORDER BY c.created_at DESC LIMIT ?""",
                (param, offset + limit),  # over-fetch per source, merge below
            ).fetchall():
                hits.append(r)
        hits.sort(key=lambda r: r["created_at"] or "", reverse=True)
        rows = hits[offset:offset + limit]
    return jsonify({"comments": [_row(r) for r in rows], "total": total})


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
    return jsonify({
        "post": _row(row),
        "media": [_row(m) for m in media],
        "comments": [_row(c) for c in comments],
    })


@app.delete("/api/sources/<source_id>")
def api_delete_source(source_id):
    """Remove a source: its per-source DB file is deleted entirely. Media
    files on disk are kept (the archive folder is the durable copy)."""
    if not db.source_exists(DATA_DIR, source_id):
        abort(404)
    db.delete_source(DATA_DIR, source_id)
    return jsonify({"ok": True})


def _row(r):
    d = dict(r)
    for k in ("meta", "tags", "reactions"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    db.get_conn(DATA_DIR, None)  # create index schema up front
    # Bind to all interfaces so phones/laptops on the same LAN can open the
    # archive too (e.g. http://<this-pc-ip>:5000). No auth: keep it LAN-only
    # and don't port-forward it to the internet.
    print("olIGArchivist running at http://127.0.0.1:5000 (LAN: http://<this-pc-ip>:5000)")
    app.run(host="0.0.0.0", port=5000, threaded=True, debug=False)