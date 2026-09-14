"""Offline checks for comment search: Facebook poster names, and per-archive scope.

Two things this pins down:

1. The logged-out Facebook comment payload carries a display name and a profile
   URL but NO handle — validated: 0 of 68,586 rows had an author_username — so
   matching `author_username` alone made a Facebook name search return nothing.
2. Comment search runs against ONE archive. Each source has its own database
   file, so a search must not quietly pool every archive together.

Uses Flask's test client: exercises the real endpoint without touching the
running server. Reads only — the Instagram branch must stay as it was.
"""
import sys

sys.path.insert(0, ".")
import app as appmod  # noqa: E402

FB = "fb:100069189880405"
IG = "ig:78341310493"
NAME = "Anne Hansen"          # confirmed by the user as a real Facebook commenter
FAILS = []


def check(name, cond, extra=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


def search(q, source=FB, by="username", limit=5):
    url = (f"/api/comments/search?q={q}&by={by}"
           + (f"&source={source}" if source else "") + f"&limit={limit}")
    return appmod.app.test_client().get(url)


c = appmod.app.test_client()

print("1/6 a Facebook poster's display name finds their comments")
r = search(NAME)
d = r.get_json()
check("200", r.status_code == 200, str(r.status_code))
check("hits returned", d["total"] > 0, f"total={d['total']}")
check("every hit is that poster",
      all(h["author_name"] == NAME for h in d["comments"]),
      str({h["author_name"] for h in d["comments"]}))
check("and the archive is named back",
      "PSL Atlanta" in (d.get("source_name") or ""), str(d.get("source_name")))

print("\n2/6 a partial name works, and is case-insensitive")
check("lowercase full name",
      search(NAME.lower()) and search(NAME.lower()).get_json()["total"] > 0)
check("substring",
      search("hans") and search("hans").get_json()["total"] > 0,
      str(search("hans").get_json()["total"]))

print("\n3/6 a search for a non-poster returns nothing")
r = search("zzzzznotaperson")
check("no false positives", r.get_json()["total"] == 0,
      str(r.get_json()["total"]))

print("\n4/6 comment text search still works")
word = "the"
r = search(word, by="text", limit=3)
check("text search returns hits", r.get_json()["total"] > 0,
      str(r.get_json()["total"]))

print("\n5/6 the search is scoped to one archive")
# A Facebook display name must NOT be found when the scope is an Instagram
# archive: pooling every database is exactly what this rules out.
r = search(NAME, source=IG)
check("a Facebook name is not found in an Instagram archive",
      r.get_json()["total"] == 0, f"total={r.get_json()['total']}")
r = search(NAME, source=None)
check("omitting the archive is refused, not silently widened",
      r.status_code == 400, str(r.status_code))
check("  ...with a message that says what to do",
      "archive" in (r.get_json().get("error") or "").lower(),
      str(r.get_json().get("error")))
r = search(NAME, source="fb:doesnotexist")
check("an unknown archive is a 404", r.status_code == 404, str(r.status_code))

print("\n6/6 Instagram keeps its handle-only search")
igconn = appmod.db.get_conn(appmod.DATA_DIR, IG)
row = igconn.execute(
    "SELECT author_username FROM comments "
    "WHERE author_username IS NOT NULL AND author_username != '' LIMIT 1"
).fetchone()
if row is None:
    check("an Instagram handle to test with", False, "no handles in that DB")
else:
    handle = row["author_username"]
    r = search(handle, source=IG, limit=3)
    check("an Instagram handle still matches", r.get_json()["total"] > 0,
          f"{handle} -> {r.get_json()['total']}")
    other = igconn.execute(
        "SELECT author_name FROM comments WHERE author_name IS NOT NULL "
        "AND author_name != '' AND LOWER(author_name) != LOWER(author_username) "
        "LIMIT 1"
    ).fetchone()
    if other is not None:
        q = other["author_name"]
        r = search(q, source=IG, limit=5)
        hits = r.get_json()["comments"]
        check("an Instagram display name is still not searched (clause unchanged)",
              all(q.lower() in (h["author_username"] or "").lower() for h in hits),
              f"{q!r} -> {r.get_json()['total']} hits")
    else:
        check("an Instagram display name is still not searched (clause unchanged)",
              True, "no distinct display name in that archive")

print()
if FAILS:
    print(f"{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("all comment-search checks passed")
