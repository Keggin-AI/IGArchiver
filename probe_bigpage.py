import sys, re, json, time, subprocess
sys.path.insert(0, ".")
from archivr.ig import WebGuest

print("IP:", subprocess.run(["curl", "-4", "-s", "https://api.ipify.org"], capture_output=True, text=True).stdout)
g = WebGuest()
prof = g.profile("pslatlanta")
html = g._last_profile_html
csrf = g._s.cookies.get("csrftoken")
lsd = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', html).group(1)
rev = re.search(r'"client_revision":(\d+)', html).group(1)
conn_id = re.search(r'"all_media_count":null,"id":"(17\d{12,16})"', html).group(1)
cursors = re.findall(r'"id":"POLARIS_\d+".{0,120}?"cursor":"([^"]+)"', html)
cursor = prof.get("posts_cursor") or (cursors[-1] if cursors else None)

form = {
    "av": "0", "__d": "www", "__user": "0", "__a": "1",
    "__req": "f", "__hs": "20708.HYP:instagram_web_pkg.2.1...0",
    "dpr": "1", "__ccg": "EXCELLENT", "__rev": rev,
    "__s": "x", "__comet_req": "7", "lsd": lsd,
    "jazoest": "2" + str(sum(ord(c) for c in lsd)), "__spin_r": rev,
    "__spin_b": "trunk", "__spin_t": str(int(time.time())),
    "__crn": "comet.igweb.PolarisLoggedOutDesktopWWWProfileRoute",
    "fb_api_caller_class": "RelayModern",
    "fb_api_req_friendly_name": "PolarisLoggedOutDesktopWWWProfilePostsTabContentQuery_connection",
    "server_timestamps": "true",
    "variables": json.dumps({"after": cursor, "first": int(sys.argv[1]) if len(sys.argv) > 1 else 10000, "id": conn_id}, separators=(",", ":")),
    "doc_id": "27389614800735091",
}
t0 = time.time()
r = g._s.post("https://www.instagram.com/api/graphql",
              headers={"accept": "*/*",
                       "content-type": "application/x-www-form-urlencoded",
                       "origin": "https://www.instagram.com",
                       "referer": "https://www.instagram.com/pslatlanta/",
                       "x-asbd-id": "359341",
                       "x-csrftoken": csrf,
                       "x-fb-friendly-name": "PolarisLoggedOutDesktopWWWProfilePostsTabContentQuery_connection",
                       "x-fb-lsd": lsd,
                       "x-ig-app-id": g.UA_APP_ID,
                       "x-ig-max-touch-points": "2"},
              data=form, timeout=60)
dt = time.time() - t0
print(f"status: {r.status_code}  size: {len(r.text)/1024:.0f} KB  time: {dt:.1f}s")
try:
    d = r.json()
except Exception:
    print("non-json:", r.text[:200])
    sys.exit(1)
if not d.get("data"):
    print("error:", (d.get("errors") or [{}])[0].get("message"))
    sys.exit(1)
conn = ((d["data"].get("node") or {}).get("polaris_ordered_timeline_connection")) or {}
edges = conn.get("edges") or []
codes = [(e.get("node") or {}).get("code") for e in edges if (e.get("node") or {}).get("code")]
print("edges:", len(edges), "unique codes:", len(set(codes)))
pi = conn.get("page_info") or {}
print("has_next:", pi.get("has_next_page"), "| end_cursor:", bool(pi.get("end_cursor")))
print("first:", codes[:3])
print("last:", codes[-3:])
