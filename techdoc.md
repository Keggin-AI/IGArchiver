# olIGArchivist — Technical Documentation

A self-hosted web application that archives public Instagram profiles (and
Facebook pages you administer) into a fully local, open-format store: SQLite
databases plus plain media files. Designed for preservation — political
pages, organizing histories, community archives — so the record survives
independent of any platform's moderation, shadowbanning, or deletion.

Everything runs on your machine. No account login is required for public
Instagram profiles. No data leaves your machine.

---

## Table of contents

1. [The 30-second overview](#the-30-second-overview)
2. [Architecture](#architecture)
3. [Guest mode: reading Instagram anonymously](#guest-mode)
4. [The post-list walk](#the-post-list-walk)
5. [The split pacer (rate management)](#the-split-pacer)
6. [Instagram archive flow](#instagram-archive-flow)
7. [Refresh flow](#refresh-flow)
8. [Facebook archiving](#facebook-archiving)
9. [Job runner and watchdog](#job-runner-and-watchdog)
10. [Storage layout and integrity](#storage-layout-and-integrity)
11. [The tuning panel](#the-tuning-panel)
12. [Usage guide](#usage-guide)
13. [Deployment](#deployment)
14. [Known limits and failure modes](#known-limits-and-failure-modes)

---

## The 30-second overview

**Stack**: Python 3.9+, Flask, SQLite, `curl_cffi` (Chrome TLS impersonation),
`instagrapi` (optional, only for logged-in mode). No build step, no external
services, no external database.

```
Browser (static JS) ──► Flask (app.py)
                          ├─► jobs.py      in-memory job runner + watchdog
                          ├─► archivr/ig.py    Instagram logic (guest + logged-in)
                          ├─► archivr/fb.py    Facebook via Graph API
                          ├─► archivr/db.py    SQLite (one file per source)
                          ├─► archivr/integrity.py  media hash verification
                          └─► data/        SQLite files + media + sessions
```

A full profile archive of ~2,300 posts (including every comment) completes in
~25 minutes on a clean IP. A full re-check (refresh) of that same archive
takes ~16 minutes and picks up only what changed.

---

## Architecture

Single Flask process, threaded. The frontend is a static single-page app
(`static/`) served by the same process — no bundler, no node_modules. All
long-running work (archives, refreshes) executes on background threads managed
by `archivr/jobs.py`; the UI polls REST endpoints for progress.

Key design invariants:

- **Idempotent.** Archiving the same profile twice never duplicates rows.
  Comments are upserted by their platform `pk`; media files are content-hashed.
- **Everything under `data/`.** The entire archive (databases, media, session
  files) is one directory. Copy it = full backup. Delete a file = delete a
  source.
- **Honest failures.** Runs never report "Finished" on a partial archive.
  Rate-limit walls abort loudly with a message saying what to do.
- **Resumable in practice.** Every archived post is banked. Cancel or crash
  mid-run, and the next run skips everything already stored.

### API surface

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/status` | GET | Instagram login state, Facebook token state |
| `/api/ig/login` | POST | One-time Instagram session save (password never stored) |
| `/api/archive` | POST | Start an archive job (`platform`, `identifier`, `amount`, `guest`) |
| `/api/refresh` | POST | Start a refresh job for an existing source |
| `/api/jobs` | GET | All jobs + progress |
| `/api/jobs/<id>` | GET | One job's progress, message, per-worker activity tiles |
| `/api/jobs/<id>/cancel` | POST | Request cancellation |
| `/api/sources` | GET | Archived sources with post/comment counts |
| `/api/tuning` | GET/POST | Live performance tuning values |
| `/api/posts` | GET | Paged posts of a source (sort/filter) |
| `/api/tags` | GET | Distinct tagged accounts for a source |
| `/media/<path>` | GET | Serves archived media files |

---

## Guest mode

`archivr/ig.py` → `class WebGuest`

The core capability: reading public Instagram **with no account**. It works
by impersonating a real browser exactly:

- **TLS fingerprint**: all HTTP goes through `curl_cffi` sessions created with
  `impersonate="chrome"` — the TLS ClientHello matches Chrome's, defeating
  JA3-style bot fingerprinting. Instagram's earlier login-wall against this
  app was triggered by *behavior* (volume), not by fingerprint — a plain
  python-requests client is rejected outright.
- **Session warm-up**: each session first visits the homepage like a browser,
  collecting anonymous cookies (`csrftoken`, `datr`, `ig_did`, `mid`).
- **Page parsing**: profile and post pages are fetched as raw HTML; embedded
  `data-sjs` JSON blobs are parsed to extract user ids, connection ids,
  post data, comment payloads, and pagination cursors.
- **GraphQL**: deeper pagination uses the same `/api/graphql` endpoint the
  website's Relay runtime uses — same form params (`lsd`, `__rev`, `__crn`,
  `doc_id`, …), same headers (`x-fb-lsd`, `x-ig-app-id`, …). Tokens are
  scraped from the most recently loaded page's HTML, so every request is
  self-consistent with a "real" browsing session.
- **Per-thread sessions**: each worker thread gets its own `WebGuest`
  (`_thread_guest()`), avoiding cookie/page-context corruption across
  concurrent workers.

Media bytes come from Instagram's CDN (`scontent-*.cdninstagram.com`) with no
cookies — an incognito browser does exactly the same. The CDN is un-gated and
un-paced.

**What guest mode cannot do**: see private profiles, read restricted
comments, or fetch anything an anonymous browser couldn't. For anything past
that, Settings → Instagram login saves a real session (via `instagrapi`;
password used once, never stored) and all flows transparently upgrade to
authenticated calls.

---

## The post-list walk

`WebGuest.all_shortcodes()` — the piece that decides whether you get 12 posts
or all 2,262.

A profile page's HTML preloads only the first ~12 posts. Getting the rest
requires paginating a GraphQL connection. Instagram currently serves two
queries for this:

1. **The legacy username-keyed query** (`PolarisLoggedOutDesktopWWWProfilePostsTabContentQuery`,
   doc_id `27553725110923321`) — variables `{"username": …}`. **This query is
   now hard rate-limited for anonymous clients** (GraphQL error `1675004`,
   "Rate limit exceeded") — it refuses from page 1 on most IPs. This silent
   truncation was the cause of archives "finishing" at ~1,267 posts.
2. **The browser's actual query** (`…PostsTabContentQuery_connection`,
   doc_id `27389614800735091`) — variables keyed by the profile's *connection
   id* (`{"id": <17-digit id>, "after": <cursor>, "first": N}`). This is what
   a real browser sends when you scroll, and it is **not** rate-limited the
   same way.

olIGArchivist uses query 2: the connection id and first cursor are extracted
from the profile HTML (with a regex fallback for parse misses), and pages are
requested with `first=750` (see [tuning](#the-tuning-panel)). At that page
size the whole 2,262-post list costs **3 requests**.

Hard-won facts about this endpoint, discovered by probing:

- Page sizes up to **750** are honored. **1000+ returns a hard HTTP 500**
  (not a clamp — a failure). The code self-heals: on a failed page it halves
  the page size and retries, so a future ceiling change degrades gracefully.
- Comments are the opposite: the comments endpoint **silently caps at ~12–14
  comments per page** no matter what `first` you send. Comment pagination is
  therefore inherently many small requests.

The walk fails loudly: a page that still fails after 5 attempts (with 15s →
75s backoff) aborts the run with "Post list incomplete — wait a bit, run again",
rather than archiving a truncated list and claiming success.

---

## The split pacer

`AdaptivePacer` — two instances, one lane each.

All guest HTTP for Instagram *pages* funnels through a shared process-wide
pacer; media CDN downloads do not. The pacer enforces a minimum gap between
requests and adapts:

- After clean responses the delay decays ~10% per call toward the *fast* floor.
- On any pushback (429, rate-limit payload, error shell) it jumps ~25% toward
  the *slow* ceiling (default 4s).

**Two lanes**, because the two kinds of traffic have completely different
gate behavior in practice:

| Lane | Applies to | Fast floor (default) | Rationale |
|---|---|---|---|
| Post pacer | profile pages, post pages, list-walk GraphQL | 0.2s | Post-page fetching is what can trigger the anonymous "login wall" state — a flag that blocks post fetches for hours regardless of pacing. Keep it polite. |
| Comment pacer | comment pagination GraphQL | 0.02s | Comment requests have never been gated at any speed tested. Near-free. |

This split came from empirical observation across many runs: the only true
request-rate counter encountered was on the profile-list GraphQL route
(mitigated by big pages), and the only state flag was the post-page login
wall (mitigated by pacing + quiet time). Comments sailed through everything.

Both floors, the backoff ceiling, the list page size, and the worker count are
live-tunable at runtime (see [tuning](#the-tuning-panel)).

---

## Instagram archive flow

`InstagramArchiver.archive_user()` (guest) — the initial full-page archive:

1. **Profile fetch** — one HTML page gives user id, counts, profile pic, and
   the first ~12 shortcodes plus the posts cursor.
2. **List walk** — `all_shortcodes()` collects every post shortcode
   (~3 requests at `first=750`). A mismatch between the profile's advertised
   post count and the walk result is surfaced in progress text.
3. **Parallel archiving** — the shortcode queue is fed to a thread pool
   (`_live_workers()`, default 12). Each post: fetch the post page HTML →
   parse the media object (urls, caption, counts, tags, first comments) →
   download media to `data/media/<source>/<pk>/` with sha256 hashing →
   upsert post + media rows → walk remaining comment pages (comment pacer)
   and upsert each batch as it arrives.
4. Progress is granular: a percent counter plus per-worker activity tiles
   ("post 12345: 437 comments fetched") so long comment walks are visibly
   alive, not hung.

`amount` semantics: `0` = the whole page; `N` = newest N posts only.

**Logged-in mode** uses the same flow with `instagrapi` private-API calls
instead of the guest web path (faster and more reliable, but tied to an
account).

---

## Refresh flow

`InstagramArchiver.refresh_user()` — re-checking an existing archive without
re-downloading the world. This is the tool's steady-state operation:

1. **Integrity pass** (`archivr/integrity.py`): every claimed-local media file
   is re-hashed (24 parallel hashers — pure local I/O) and compared to the
   stored sha256. Missing/empty/mismatched files get their `local_path`
   cleared, marking them for re-download. Recently verified files
   (< 7 days) are skipped.
2. **Counts diff**: one cheap post fetch per archived post (12 workers, post
   pacer) compares live like/comment totals to stored values. Only posts whose
   counts changed — plus the media-repair set — get the full treatment.
   For a quiet profile this is nearly all 2,262 fetches and no full refreshes.
3. **Changed-post refresh**: full archive treatment only for the stale set.
4. **Comment sweep**: all posts, in parallel, walking every comment page again
   (comment pacer — near-free) so comments added since the last run are
   picked up. Per-page ticks keep the watchdog happy on mega-threads.

Result, measured: a 2,262-post / 57.6k-comment archive fully re-verified in
**~16.5 minutes** with zero errors, picking up any new comments and any count
changes.

---

## Facebook archiving

`archivr/fb.py` — same contract (idempotent, hashed, refresh sweeps comments),
two transports:

### Guest mode (default, no login)

With no token configured — or with the *Guest* box checked — Facebook pages
archive exactly like Instagram's guest mode: `FbGuest` impersonates a Chrome
TLS fingerprint via `curl_cffi`, visits the page HTML once to collect the
anonymous cookies (`datr`, `sb`) plus the LSD token and client revision, then
replays the exact Relay operations the logged-out browser sends against
`/api/graphql`:

| Operation | doc_id | Notes |
|---|---|---|
| `ProfileCometTimelineFeedRefetchQuery` | `29183747561227112` | 3 stories/page — `count` is **hard-capped at 3** (tested 3→750; no big-page trick like Instagram) |
| `CommentListComponentsRootQuery` | `28606658605652949` | first 10 comments, intent = ALL (unfiltered chronological) |
| `CommentsListComponentsPaginationQuery` | `38793230253624502` | next pages via `commentsAfterCursor` |
| `Depth1CommentsListPaginationQuery` | `27885623341116045` | hidden replies; each comment's own `expansion_token` (found in the raw stream window following the comment id) is bound to that comment and is **required**. ~11 replies per request regardless of `repliesAfterCount` |

Ids come free: the story's base64 `Uzpf…` id decodes to `pageId:postId:postId`,
the comment feedback id is `feedback:<post id>`, and replies address their
comment as `feedback:<commentId>`. Media (photos via `photo_image.uri`, videos
via `playable_url*`/`browser_native_*`) downloads cookie-less from fbcdn.

**Pacing.** Facebook serves tiny fixed pages, so an archive is many small
requests. FbGuest has its **own pacers, separate from Instagram's** — no
Facebook rate limits have been measured, so the floors start conservative
(feed 0.75 s, comments 0.25 s, backoff ceiling 8 s, 4 workers) and both decay
10 % on clean responses / jump 25 % toward the ceiling on any pushback. They
tune live via `fb.fb_set_tuning()`.

The identifier accepts a full page URL (`facebook.com/pslatlanta`), a vanity
name, or a numeric page id. Validated 2026-09-12: full walk of a 420-comment
reel (420 top-level + 74 replies) and a two-post archive of `pslatlanta` with
media, zero errors. Doc ids are Facebook-published persisted queries — when
Facebook ships, all four start failing at once and need re-capture from a
DevTools session (same method as the original discovery).

#### No big-page trick exists on Facebook (probed 2026-09-13)

Instagram's rate-limit workaround was page size — `count: 750` returns 750
posts, so a whole profile costs a couple of requests. Facebook has **no
equivalent**, and every plausible lever has been tested and closed off:

| Lever tried | Result |
|---|---|
| Feed `count` 3/10/30/100/750, `stream_count` | always exactly **3** stories |
| Feed `count: -1` | **rejected** — `code 1675014`, `"Asked for \"-1\" objects, which is invalid."` |
| Reply `repliesAfterCount` -1 / 600 / null | always ~**11** replies + cursor (value ignored) |
| Reply expansion with no `expansionToken` | **0** replies (255-byte error body) |
| Root comments `count` / `commentsCount` / `first` / `limit` | always exactly **10**; payload reports `"page_size": 10` |
| `commentsAfterCount` on the pagination op | ignored — same page either way |
| `/api/graphqlbatch/` batching | **HTTP 404** — retired |
| `mbasic.facebook.com`, mobile surfaces | login-walled for logged-out |
| Profile HTML | JS shell (1 permalink per ~963 KB) |
| Permalink HTML, plain and `?_fb_noscript=1` | **0** comments server-rendered (1.75 MB shell) |

Both page sizes are server-side hard caps: there is no request shape that
returns more, so the only lever is *fewer requests for the same data*. That is
why the effort lives in pacing, the cooldown gate, and the skip logic below
rather than in query shaping.

**Reply threads are the expensive part.** `repliesAfterCount` is *ignored* —
probing a comment Facebook reports as having **492 replies** returned exactly
**11** replies plus a cursor, identically for `-1`, for `600`, and for `null`
(the value the browser sends). The reply page size is server-fixed, so a deep
thread costs one request per ~11 replies: that single comment is ~45 requests,
and the archive holds comment threads of 487 stored replies. `expansionToken`
is also **required** — omitting it returns a 255-byte body with zero replies —
so a comment's replies can only be expanded after that comment has surfaced in
a paged response.

Note `-1` does *not* mean "give me everything" anywhere. On the top-level
comments connection `commentsAfterCount: -1` returns exactly **10** (the
default page), and on the **feed** `count: -1` is rejected outright —
`code 1675014`, `summary "Invalid Slice"`,
`debug_info: Asked for "-1" objects, which is invalid.`

#### Alternative surfaces audited (2026-09-13)

Every logged-out alternative to the www GraphQL path has been measured. Run
`probe_fb_surface_audit.py` to re-check — it prints a verdict per surface and
flags anything that has changed, so a reopened door is noticed rather than
re-discovered:

| Surface | Result |
|---|---|
| `m.facebook.com/<page>/` | **302 → `www.facebook.com/<page>/?_rdr`** — retired, serves the www JS shell |
| `mbasic.facebook.com/<page>/` | **login wall** (with and without the `noscript=1` cookie) |
| `free.facebook.com/<page>/` | login wall |
| `plugins/post.php`, `plugins/video.php`, `plugins/page.php` | HTTP 200 but **JS shell** — 0 content signals |
| `feeds/page.php?format=rss20` (legacy RSS) | **HTTP 404** — dead since ~2015 |
| `/api/graphqlbatch/` | HTTP 404 — retired |

Two published, still-maintained GitHub projects were examined as well, and
neither offers a way in from a logged-out IP:

* **`kevinzg/facebook-scraper`** — scrapes **mobile HTML**, not GraphQL:
  `https://m.facebook.com/<account>/`, posts selected by
  `article[data-ft*="top_level_post_id"]`, a Safari/macOS UA, and `noscript=1`
  set as a **cookie** (not the `?_fb_noscript=1` query param, which may do
  nothing). Its only page-size lever is a `num_to_fetch` parameter on the
  pagination URL (`posts_per_page` option, default 4) — but the surface it
  depends on now redirects or login-walls, so none of it is reachable guest-side.
* **`yt-dlp`** — extracts individual videos only, and a large share of its own
  Facebook test cases are marked `'skip': 'Requires logging in'`.

A trap worth recording: counting the bare string `top_level_post_id` in a
response looks like success but is a **false positive** — the www shell embeds
Relay *tracking JSON* (`"tracking":"{\"qid\":…,\"mf_story_key\":…,
\"top_level_post_id\":…` and `"story":{…}`) containing that key for the one
story it pre-renders. Verified: 2 bare hits, but `data-ft="…"` matches and
`<article>` elements were both **0**. Always match the real selector.

The root comment page also hands back `"count"`, `"page_size"` and
`"total_count"` for the post before any paging, plus
`replies_fields.total_count` per comment. `total_count` counts comments that
are **never served** to logged-out viewers (hidden as offensive/off-topic/spam
— the response's own `behind_the_fold_subtext` says so), which is why a thread
can sit below its `total_count` forever. `_comments_complete()` treats a walk
that reached the natural end of the thread as settled for exactly this reason:
re-paging such a post costs ~43 requests and returns nothing.

#### Per-post fetch from a stored shortlink: why it is not used for bulk work

A stored post permalink *does* load live. One GET of a post URL returns the
post's own payload (a 1.7 MB shell for a reel) carrying `reaction_count`,
`comment_count`, `total_comment_count`, `browser_native_{hd,sd}_url` and
`fbcdn` media URLs. It is genuinely useful for reaching **one** post, and it is
the only way to target a post the feed walk no longer serves.

It is not the right tool for repairing a whole archive, for two measured
reasons:

1. **Cost.** A permalink GET is one request for one post; a feed page is one
   request for three. A full sweep of 1,555 posts is ~519 requests via the feed
   and ~1,555 via permalinks — roughly 3× worse for the same coverage. Per-post
   fetching is worth it only when the target set is small.

2. **The payload is a different, harder shape.** Permalink HTML has no
   `comet_sections`, so `story_media()` / `story_counts()` return nothing on it.
   Its JSON is split across ~146 `<script type="application/json">` blobs that
   hold *other* posts (recommendations), not the one requested — the requested
   post appears only in raw JSON elsewhere, and the video URLs live inside a
   **JSON-escaped string** (`\"browser_native_hd_url\":\"https://…\"`) in a
   separate `Video` node, with the Story attachment carrying just the media
   **id**. Matching those up needs a purpose-built, escape-tolerant parser.

A `CometSinglePostDialogContentQuery` (the permalink dialog op, doc_id
`28816983304573181`) would return clean JSON instead, but it is keyed by
`storyID`, and **that is not constructible from what the archive stores**. It
is not a simple function of page id and post id: for the reel
`2489517154876738` it encodes `I<page_id>:<post_id>:<post_id>`, but for
`1212894741026844` it encodes `I<page_id>:VK:<video_id>` — the *video* id, which
is only discoverable from the payload you were trying to fetch. So the dialog
op needs a preceding HTML GET, making it 2 requests per post.

**Conclusion:** media repair walks the feed and re-uses `_guest_archive_post`,
the one parser already proven to yield attachments for these posts. Anything
per-post stays for targeted work on a handful of ids.

### Graph API (token, for pages you administer)

The original path: the official **Graph API** with a token for a page you
administer (`pages_show_list` user token unlocks all managed pages; a page
token covers one). Token stored at `data/sessions/fb_token.json`. Guest mode
runs automatically whenever no token is configured.

---

## Job runner and watchdog

`archivr/jobs.py`

- Jobs run on daemon threads; the UI polls `/api/jobs/<id>`. Jobs are in-memory
  only — restart clears them (fine for a local tool; the *archive* state is
  all in SQLite, so a restart never loses archive progress, only the progress
  display).
- Each job exposes three hooks to its worker function: `progress(pct, msg)`,
  `activity(workerName, msg | None)`, and `cancel()` (checked between HTTP
  requests; raises `JobCancelled` to unwind the pool).
- **Watchdog**: every 15s it scans activity tiles; a worker silent for
  **300s** is considered hung and its job is cancelled. Cancellation from the
  watchdog reports honestly ("Auto-cancelled — worker 'x' stuck on '…'")
  instead of masquerading as a user cancel — a bug we hit and fixed where a
  rate-limit stall showed up in the UI as "Cancelled by user".

---

## Storage layout and integrity

```
data/
├── db/
│   ├── index.db              global source index (sources table)
│   └── ig_<pk>.db            one SQLite per source:
│       ├── posts             id, pk, shortcode, caption, taken_at, counts, tags…
│       ├── media_files       per-file: url, local_path, sha256, verified_at
│       ├── comments          pk, post_id, author, text, created_at
│       └── comment_authors   denormalized author info for fast search
├── media/
│   └── ig_<pk>/<post_pk>/    item1.jpg, poster1.jpg, …  (hash-verified)
└── sessions/
    ├── ig_session.json       optional Instagram session (login mode)
    └── fb_token.json         optional Facebook token
```

Why one DB file per source: deleting a source is removing one file; copying a
source is copying one file; a runaway refresh can't bloat the global index.
A legacy single-`archive.db` layout auto-migrates on first touch (original
kept as `.bak`).

Every media file is sha256-hashed at download; refresh re-verifies (see
[integrity](#refresh-flow)). An edit to any stored file is detected on the
next refresh and repaired from the CDN.

### Media repair (Facebook)

`verify_source()` can only inspect rows that **already exist**, and the refresh
only ever hands the media step the newest posts the feed walk returns. A post
archived with no media therefore had no path back: no rows for the verifier to
see, and no refresh that would re-request it. That is how 1,290 of a 1,555-post
Facebook archive came to hold no media while every refresh reported success.

`Repair media` closes that gap. It walks the feed — 3 posts per request, the
cheapest way to reach any depth — and re-archives only the posts that hold no
usable file, with the comment walk suppressed so it is media work only. Posts
it passes on the way get their live counts refreshed for free, which is also
what un-freezes threads whose stored count had gone stale. It stops as soon as
nothing is left to fetch, and it reports the posts the feed did not serve
rather than dropping them silently.

Two safeguards: a post whose story genuinely offers no fetchable media is
counted in `meta.media_repair_attempts` and dropped from the candidate set
after `FB_MEDIA_REPAIR_ATTEMPTS` (3) tries, so a dead post is not re-requested
forever; and a post counts as repaired only if a usable file actually landed,
not merely because no exception escaped (the media step swallows per-item
download failures into placeholder rows).

#### Root cause: the cancel landed between the row and the media

A post's row is committed **before** the media download loop, and the first
abort checkpoint sits immediately after the commit. A job cancelled in that
window therefore leaves a post typed `video`/`image` with zero media rows and
nothing on disk — exactly the fingerprint the 1,290 medialess posts share, and
why their `taken_at` boundary is a 33-minute gap rather than a natural
distribution. The run that was auto-cancelled at 265 posts left media for
precisely 265 and none after it. That is an interruption-atomicity bug, not a
download bug: the URLs were never tested, so repair simply finishes the job the
cancel cut short.

#### Archive holes: a post with no row at all

A run killed *before* a post's row exists leaves no row, which is invisible to
both the media query (it selects stored posts) and `verify_source()` (it only
looks at existing rows). The walk has already paid to see the post, so repair
stores it — deliberately `media_only`. The row it writes is what makes the post
visible to the refresh's comment sweep, which walks **every** stored post and
sees 0 stored against Facebook's count; the comments therefore arrive on the
next refresh without this run ever touching a comment endpoint. That preserves
the property that matters: reply expansion is the one operation that has
tripped a hard `1675004`, and media repair still cannot reach it.

#### Does the walk really un-freeze stale comment counts? Yes (validated 2026-09-13)

`_comments_complete` compares stored comments against a number, and for 819
posts here the only number available was the `comment_count` column — which had
been written **equal to our own row count** (all 819 are `stored == 0`,
`comment_count == 0`), making the comparison a tautology that can never fail.
That is why late comments on old posts were unreachable.

The fix works only if the feed actually reports a comment count for old posts,
so it was measured rather than assumed. Opened at three points in the timeline
(`probe_fb_oldcounts.py`, one feed page each):

| Window | `comment_count` served |
|---|---|
| live cursor | 2, 0, 2 |
| 2023-06 | 0, 1, 0 |
| 2021-06 | 0, 0, 3 |

So the field is present that deep — including honest zeros — which means
`_touch_post_counts()` records a current number for every post the repair walk
passes, and a thread that was "complete" by tautology becomes sweepable again
the moment its real count is bigger. `probe_fb_media_repair.py` section 11
pins that reversal. Consequently the 819 are genuinely low/zero-comment posts,
not silently skipped ones — the archive is not hiding comments on them.

Residual: the walk stops once nothing needs repair, so posts *deeper* than the
last repaired one keep their old count that run.

`POST /api/sources/<id>/repair-media` with optional `max_posts` (bound the
walk for a first look) and `only` (a list of post ids).

#### Searching comments by commenter

`GET /api/comments/search?by=username` matched `author_username` only, which
is how Instagram exposes a commenter. The logged-out Facebook payload carries
no handle at all — validated 2026-09-13: **0 of 68,586** comment rows had one,
while 68,585 had a display name and 36,715 a profile URL — so a Facebook name
search silently returned nothing. The clause is now built per source: an
Instagram source keeps the handle-only match **unchanged**, a Facebook source
matches handle *or* display name. Comment search is the one place the two
platforms genuinely differ in the shape of what they store, so the difference
is handled at the query rather than by loosening the match for everyone.
Replies are stored with `parent_external_id` set (18,957 of 68,214 here), so
both top-level comments and replies surface in search.

The search is **per archive, not per install**. Each source has its own
database file, so `source` is required: an empty one is a 400 rather than a
silent promotion to "search everything", and an unknown one is a 404. The UI
carries an archive picker that follows whichever archive you have open and
falls back to the first. Pooling the databases was the wrong default — a name
found in one archive says nothing about another, and the merged result count
was the sum of unrelated answers.

Global comment search across all sources is served from the SQLite
`comments` tables (username or full-text, via `/api/sources` search).

---

## The tuning panel

Settings → **Performance** — five live dials, each with an ⓘ tooltip explaining
what it does and its recommended value. Backed by `GET/POST /api/tuning`
(`ig.get_tuning()` / `ig.set_tuning()`; values validated and clamped; changes
apply to the next job).

| Dial | Default | Why it matters |
|---|---|---|
| **Posts per list page** | 750 | Requests-per-list-walk = ceil(posts ÷ this). **Do not lower** — small pages mean many rapid requests, which trips the list route's rate limit (the walk then aborts honestly). Above ~900 the endpoint hard-fails (HTTP 500); the walk self-heals by halving, but you lose time. |
| **Post request delay (s)** | 0.2 | Gap between post-page requests. This is the dial that influences the anonymous login-wall. **Do not move much lower** to avoid walls; if walled, only quiet time (or a new IP) lifts it. |
| **Comment request delay (s)** | 0.02 | Gap between comment-page requests. Comments have never been gated at any tested speed; near-zero is fine and makes mega-comment posts finish fast. |
| **Backoff delay (s)** | 4.0 | Ceiling both pacers back off to after any pushback. Higher = more cautious recovery. |
| **Workers** | 12 | Parallel archive workers. More = faster, but aggregate request rate scales as workers ÷ delay, which is what can attract gates. Applies to archive, refresh, and re-download pools alike. |

---

## Usage guide

### First run

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt   # (Linux/mac: .venv/bin/pip)
.venv/Scripts/python app.py                     # serves http://127.0.0.1:5000
```

### Archiving a public Instagram profile (no account)

1. Open the app → **Archive a page**
2. Platform: **Instagram**, username (e.g. `pslatlanta`), amount **0** (all posts)
3. Check **Guest**, click **Archive**
4. Watch the progress bar and per-worker tiles. A full profile takes ~10–25
   minutes depending on post count and comment volume.
5. The source appears under **Archived sources** — **View** to browse the grid,
   open posts for full metadata and comment threads, search comments by
   `@username` or text across the whole archive.

### Refreshing an archive

**Refresh** on the source card (or select specific posts → *Refresh selected*).
The refresh does integrity verification, a counts-diff, targeted updates, and
a full comment sweep. Expect ~10–20 minutes for a large source; new comments
and edited counts are picked up; corrupt/missing media is repaired
automatically.

### Optional: logged-in mode

Settings → Instagram login. One-time; the session is saved, the password is
not. Logged-in runs use the private API: faster, more reliable, works for
followed/private content — but every request is associated with the account.
Guest mode exists precisely to avoid that.

### Facebook pages

Settings → Facebook token (user token with `pages_show_list`, or a page
token). Then Archive a page → Facebook → page id.

### Tuning

Performance panel — defaults are the tested sweet spot. The two warnings that
matter: don't lower *Posts per list page* (rate-limit on the list route), and
don't lower *Post request delay* much (login-wall state). Comments you can
practically uncap.

---

## Deployment

The stack is deliberately boring: a single Flask process + SQLite + files.

### Bare metal / home server (recommended)

```bash
git clone <repo> && cd IGARCHIVE
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py   # binds 0.0.0.0:5000 — LAN-accessible, no auth
```

The server deliberately binds all interfaces so phones/laptops on the LAN can
browse the archive. There is **no authentication** — keep it LAN-only and do
not port-forward it to the internet.

systemd unit (Linux):

```ini
[Unit]
Description=olIGArchivist
After=network.target

[Service]
WorkingDirectory=/opt/IGARCHIVE
ExecStart=/opt/IGARCHIVE/.venv/bin/python app.py
Restart=on-failure
User=archive

[Install]
WantedBy=multi-user.target
```

Backup = copy `data/`. Migration = copy `data/`.

### Docker sketch

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["python", "app.py"]
```

with `-v ./data:/app/data` for persistence.

### The IP-reputation caveat

Instagram's gates key on **IP reputation**, and this tool was developed and
proven on residential connections. Datacenter IPs (AWS/GCP/Azure) are more
suspicious to Instagram than home IPs — guest mode may hit walls faster on a
cloud box. Best deployment targets, in order:

1. **A home server / homelab** (your residential IP — proven territory)
2. **A small VPS** — workable, but tune conservatively (lower workers, higher
   post delay) and expect occasional quiet-time pauses
3. Behind a residential proxy — works, adds cost and fragility

Since every archived post is banked and runs are resumable, hitting a wall is
never data loss — it's a "wait and rerun" situation, and the UI tells you so.

---

## Known limits and failure modes

| Symptom | Cause | What happens / what to do |
|---|---|---|
| Archive "finishes" but misses posts | *(fixed)* legacy list query was silently rate-limited | Now uses the browser's `_connection` query; incomplete lists abort loudly |
| "Only N/2262 posts could be fetched — login wall" | IP flagged by Instagram's anonymous gate | Wait 2–24h of quiet, or change IP (router reboot on dynamic ISPs); rerun |
| "Post list incomplete: Instagram stopped serving pages at N posts" | List-route rate limit mid-walk | Wait a bit, rerun — already-archived posts are skipped fast |
| Job says "Auto-cancelled — worker stuck on …" | Watchdog killed a genuinely stuck worker (300s silent) | Rerun; if reproducible on the same post, check that post's comment volume |
| Comment walk seems slow on one post | Mega-threads (~11k comments = ~950 server-capped pages) | Expected; other workers keep processing other posts |
| `first=750` suddenly fails on the list | Instagram changed the page-size ceiling | The walk self-heals by halving; optionally lower the dial |
| Everything fails from an IP | Quota burned / login-wall state | Quiet time heals it; the tuning panel exists to avoid re-triggering |

### Behavior guarantees

- Cancel/crash never loses archived data; reruns skip what's stored.
- Media files are content-addressed (sha256) and re-verified weekly-by-default.
- Runs report partial success as failure — the UI never lies about coverage.
- No Instagram account is required or touched unless you opt into login mode.

---

*Document generated from the codebase state of 2026-09-12 (commits
`18d7e18`..`b918a45`). If the code and this doc disagree, the code wins —
and Instagram's anonymous endpoints change without notice.*
