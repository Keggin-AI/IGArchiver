# olIGArchivist

Local web app that archives an **Instagram profile** or a **Facebook page** you
have access to: media files, post dates, captions, like/share counts, tagged
people, and every comment — and it **retroactively picks up new comments** on
already-archived posts whenever you refresh.

Everything is stored on your machine under `data/`:

```
data/
  archive.db            SQLite index (posts, comments, media metadata, hashes)
  media/                downloaded media, one folder per source and post
  sessions/             Instagram session cookies + Facebook token
```

Every media file is recorded with its **source URL**, **SHA-256 content hash**,
size, and archive timestamp. Posts carry their permalink, publish time, and
when they were first archived / last refreshed.

## Requirements

* Python 3.9+
* **No accounts.** Both Facebook pages and public Instagram profiles archive
  logged-out in guest mode — no login, no tokens, no API keys.
* *Optional:* an Instagram login (Settings) uses your session instead of
  guest mode, and an optional Facebook Graph token unlocks deeper fields on
  pages you administer (see below). Neither is required.

## Setup & run

### One click (Windows)

Double-click **`start.bat`**. It finds your Python install, creates a virtual
environment, installs dependencies, starts the server, and opens the UI.
On first run it also downloads the analysis model (~110 MB) from HuggingFace
in the background, so topic tagging and campaign detection are ready the
first time you click Analyze.

Only prerequisite: **Python 3.9–3.12** from <https://www.python.org/downloads/>
(tick "Add python.exe to PATH" during install).

### Manual

```bat
git clone https://github.com/Keggin-AI/IGArchiver
cd IGArchiver
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python app.py
```

Open <http://127.0.0.1:5000>.

The analysis models (used for post topics and bot/campaign detection) are
**not** in the repo — they download automatically from HuggingFace on first
startup (~110 MB, cached under `data/models/`). Archiving works before and
without the download; analysis falls back to hashtag-only tags until the
model is present.

## Using it

1. **Optional: Settings → Instagram login** — archiving works without it
   (guest mode), but logging in uses your session for Instagram fetches.
   The session is saved to `data/sessions/ig_session.json`; the password is
   never stored. Facebook never needs a login.
2. **Settings → Facebook token** — paste a Graph API access token
   (see below). If it's a user token with `pages_show_list`, all your managed
   pages show up as pills.
3. **Archive a page** — pick the platform, enter the Instagram username or
   the Facebook page URL / name / id, choose how many posts (0 = everything),
   hit *Archive*. Neither platform needs a login: Facebook pages and public
   Instagram profiles both archive in guest mode.
   Progress streams in the browser.
4. **Refresh** — on any source re-fetches the newest posts *and* re-scans the
   comments of every already-archived post, so comments that were left after
   the original archive get added. Like/comment counts are updated too.
   Media files are only downloaded once (failed downloads are retried).

## Facebook guest mode (default)

No setup — enter a page URL, name, or numeric id and archive. The app replays
the same GraphQL calls an anonymous browser makes (feed pagination, the
"all comments" list, reply expansion), paced conservatively through its own
Facebook-specific rate limiter. Page sizes are server-capped (3 posts, 10
comments per request), so large pages take a while — the progress bar and
per-post tiles show it working.

## Facebook token (optional, for managed pages)

Guest mode reads public pages. For deeper fields on pages you administer, a
token from [developers.facebook.com](https://developers.facebook.com) can be
pasted in Settings:

1. Create an app (type *Business*), add the **Facebook Login** product.
2. Get a **User access token** with `pages_show_list` and `pages_read_engagement`
   permissions (Graph API Explorer works for testing).
3. Paste that token into Settings. The app lists your pages via `/me/accounts`
   and remembers each page's own token, so you can archive any of them.

A page-scoped access token (from Graph API Explorer → *Get Page Access Token*)
also works for that single page.

## Notes & limitations

* Instagram no longer exposes public share counts — `share_count` is stored
  as `NULL` for Instagram posts.
* Facebook reaction *types* (love/haha/wow…) aren't in the post payload, so
  only the total reaction count is stored.
* Instagram comments are fetched newest-first in pages; the retroactive scan
  upserts by comment id, so it is safe to run repeatedly.
* Deleting a source in the UI removes it from the index only; the files under
  `data/media/` are kept.
* Be polite: archiving runs with delays between Instagram requests to avoid
  tripping rate limits. A full re-comment-scan of a large account can take a
  while — progress is shown per post.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/ig/login` | save an Instagram session |
| POST | `/api/fb/token` | save a Facebook token |
| GET | `/api/fb/pages` | pages reachable with the saved token |
| POST | `/api/archive` | start an archive job |
| POST | `/api/refresh` | start a refresh job (new posts + new comments) |
| GET | `/api/jobs/<id>` | job progress |
| GET | `/api/sources` | archived pages |
| GET | `/api/posts?source=<id>` | post list |
| GET | `/api/posts/<id>` | post detail (media, comments, tags) |
| GET | `/media/<path>` | downloaded media |