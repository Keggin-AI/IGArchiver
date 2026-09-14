"""Probe 5: does www.facebook.com serve an anonymous /api/graphql like IG does?
Try the cursor values against a generic profile-posts query."""
from curl_cffi import requests as creq
import re, json, time

s = creq.Session(impersonate="chrome")
UA = {"Accept-Language": "en-US,en;q=0.9"}

# get page + tokens like IG guest mode
r = s.get("https://www.facebook.com/pslatlanta/about/", timeout=30, headers=UA)
t = r.text
csrf = None
m = re.search(r'"csrf_token":"([^"]+)"', t)
if not m:
    m = re.search(r'csrftoken=([^;\"\']+)', r.headers.get("set-cookie", ""))
lsd = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', t)
rev = re.search(r'"client_revision":(\d+)', t)
print("csrf:", bool(m), "lsd:", bool(lsd), "rev:", rev.group(1) if rev else None)
if not lsd:
    print("no LSD token — anonymous FB graphql likely not available")
else:
    cursors = re.findall(r'"cursor":\s*"([A-Za-z0-9_\-+=/]{10,})"', t)
    form = {
        "av": "0", "__d": "www", "__user": "0", "__a": "1", "__req": "f",
        "__hs": "HYP:comet_pkg.2.1...0", "dpr": "1", "__ccg": "EXCELLENT",
        "__rev": rev.group(1) if rev else "0", "__s": "x", "__comet_req": "7",
        "lsd": lsd.group(1), "jazoest": "22349",
        "__spin_r": rev.group(1) if rev else "0", "__spin_b": "trunk",
        "__spin_t": str(int(time.time())),
        "fb_api_caller_class": "RelayModern",
        "fb_api_req_friendly_name": "PagesProfileFeedContentContainerQuery",
        "server_timestamps": "true",
        "variables": json.dumps({"pageID": "102045335345075", "count": 10}, separators=(",", ":")),
    }
    r2 = s.post("https://www.facebook.com/api/graphql/",
                headers={"content-type": "application/x-www-form-urlencoded",
                         "origin": "https://www.facebook.com",
                         "referer": "https://www.facebook.com/pslatlanta/",
                         "x-fb-friendly-name": "PagesProfileFeedContentContainerQuery",
                         "x-fb-lsd": lsd.group(1),
                         "x-csrftoken": (m.group(1) if m else lsd.group(1))},
                data=form, timeout=30)
    print("graphql:", r2.status_code, r2.text[:200])
