import sys, re, json, time
sys.path.insert(0, ".")
from archivr.ig import WebGuest

g = WebGuest()
SHORTCODE = "DIDHHLNtxFl"
html = g._get_html(f"https://www.instagram.com/p/{SHORTCODE}/")
g._last_post_html = html
csrf = g._s.cookies.get("csrftoken")
lsd = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', html).group(1)
rev = re.search(r'"client_revision":(\d+)', html).group(1)
pk = "3603755406229705061"

i = html.find('"comments_connection"')
depth = 0
for j in range(i, min(i + 2_000_000, len(html))):
    if html[j] == '{':
        depth += 1
    elif html[j] == '}':
        depth -= 1
        if depth == 0:
            blob = html[i:j+1]
            break
# end_cursor is a JSON string token in the page; decode it to the actual value
token = re.search(r'"end_cursor":("(?:[^"\\]|\\.)*")', blob)
raw_cursor = json.loads(token.group(1))
print("cursor:", raw_cursor[:70], "...")

def fetch_comments(first, after):
    form = {
        "av": "0", "__d": "www", "__user": "0", "__a": "1",
        "__req": "f", "__hs": "20708.HYP:instagram_web_pkg.2.1...0",
        "dpr": "1", "__ccg": "EXCELLENT", "__rev": rev,
        "__s": "x", "__comet_req": "7", "lsd": lsd,
        "jazoest": "2" + str(sum(ord(c) for c in lsd)), "__spin_r": rev,
        "__spin_b": "trunk", "__spin_t": str(int(time.time())),
        "__crn": "comet.igweb.PolarisLoggedOutDesktopWWWPostRoute",
        "fb_api_caller_class": "RelayModern",
        "fb_api_req_friendly_name": "PolarisLoggedOutDesktopWWWPostCommentsPaginationQuery",
        "server_timestamps": "true",
        "variables": json.dumps({"after": after, "first": first, "media_id": pk}, separators=(",", ":")),
        "doc_id": "27659279553772821",
    }
    r = g._s.post("https://www.instagram.com/api/graphql",
                  headers={"accept": "*/*",
                           "content-type": "application/x-www-form-urlencoded",
                           "origin": "https://www.instagram.com",
                           "referer": f"https://www.instagram.com/p/{SHORTCODE}/",
                           "x-asbd-id": "359341",
                           "x-csrftoken": csrf,
                           "x-fb-friendly-name": "PolarisLoggedOutDesktopWWWPostCommentsPaginationQuery",
                           "x-fb-lsd": lsd,
                           "x-ig-app-id": g.UA_APP_ID,
                           "x-ig-max-touch-points": "2"},
                  data=form, timeout=30)
    try:
        d = r.json()
    except Exception:
        return "nonjson", None, None
    if not d.get("data"):
        return (d.get("errors") or [{}])[0].get("message", "?"), None, None
    media = d["data"].get("xig_polaris_media") or {}
    conn = media.get("comments_connection") or {}
    return "OK", len(conn.get("edges") or []), conn.get("page_info") or {}

time.sleep(3)
msg, n, pi = fetch_comments(24, raw_cursor)
print(f"control first=24: {msg} edges={n} has_next={pi.get('has_next_page') if pi else None}")
if msg == "OK" and pi and pi.get("end_cursor"):
    c2 = pi["end_cursor"]
    for first in (50, 100, 200):
        time.sleep(6)
        msg, n, pi = fetch_comments(first, c2)
        print(f"first={first:>4}: {msg} edges={n} has_next={pi.get('has_next_page') if pi else None}")
        if msg != "OK":
            break
        c2 = pi.get("end_cursor") or c2
