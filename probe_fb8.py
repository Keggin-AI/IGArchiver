"""Probe 8: search FB's JS bundles for the ProfileCometTimelineFeedQuery doc_id,
then replay the feed query anonymously."""
from curl_cffi import requests as creq
import re, json, time

s = creq.Session(impersonate="chrome")
UA = {"Accept-Language": "en-US,en;q=0.9"}
r = s.get("https://www.facebook.com/pslatlanta/", timeout=30, headers=UA)
t = r.text
srcs = [x for x in re.findall(r'<script src="(https://static\.xx\.fbcdn\.net[^"]+)"', t)
        if x.endswith(".js") or ".js/" in x or "/rsrc.php/" in x]
srcs = list(dict.fromkeys(srcs))
print("bundles to scan:", len(srcs))

doc_id = None
for b in srcs:
    try:
        rb = s.get(b, timeout=20)
    except Exception:
        continue
    txt = rb.text
    if "ProfileCometTimelineFeedQuery" not in txt:
        continue
    for m in re.finditer(r'"ProfileCometTimelineFeedQuery"', txt):
        w = txt[max(0, m.start()-400): m.start()+100]
        ids = re.findall(r'\b(\d{16,20})\b', w)
        if ids:
            doc_id = ids[-1]
            print("candidate doc_id:", doc_id)
            print("  context:", w[-200:].replace("\n", " "))
            break
    if doc_id:
        break

if not doc_id:
    print("no doc_id found in bundles")
else:
    m = re.search(r'"collectionToken":"([A-Za-z0-9_/=+]+)"', t)
    token = m.group(1)
    lsd = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', t).group(1)
    rev = re.search(r'"client_revision":(\d+)', t).group(1)
    form = {
        "av": "0", "__d": "www", "__user": "0", "__a": "1", "__req": "f",
        "dpr": "1", "__ccg": "EXCELLENT", "__rev": rev, "__s": "x",
        "__comet_req": "7", "lsd": lsd, "jazoest": "22349",
        "__spin_r": rev, "__spin_b": "trunk", "__spin_t": str(int(time.time())),
        "fb_api_caller_class": "RelayModern",
        "fb_api_req_friendly_name": "ProfileCometTimelineFeedQuery",
        "server_timestamps": "true",
        "variables": json.dumps({
            "UFI2CommentsProviderCommentsKey": "CometFeedStoryQuery",
            "collectionToken": token,
            "count": 8,
            "cursor": None,
            "feedLocation": "PAGE",
            "pageID": "102045335345075",
            "privacySelectorRenderLocation": "COMET_STREAM",
            "renderLocation": "page",
            "scale": 1,
        }, separators=(",", ":")),
        "doc_id": doc_id,
    }
    rr = s.post("https://www.facebook.com/api/graphql/",
                headers={"content-type": "application/x-www-form-urlencoded",
                         "origin": "https://www.facebook.com",
                         "referer": "https://www.facebook.com/pslatlanta/",
                         "x-fb-friendly-name": "ProfileCometTimelineFeedQuery",
                         "x-fb-lsd": lsd, "x-csrftoken": lsd},
                data=form, timeout=30)
    print("feed query:", rr.status_code, rr.text[:300])
    if '"node"' in rr.text:
        print("STORY COUNT:", rr.text.count('"__typename":"Story"'),
              "| message fields:", rr.text.count('"message"'))
