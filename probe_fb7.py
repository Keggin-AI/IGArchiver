"""Probe 7: replay ProfileCometTimelineFeedQuery anonymously.
Find its doc_id in the page's JS bundle references, use the collectionToken."""
from curl_cffi import requests as creq
import re, json, time

s = creq.Session(impersonate="chrome")
UA = {"Accept-Language": "en-US,en;q=0.9"}
r = s.get("https://www.facebook.com/pslatlanta/", timeout=30, headers=UA)
t = r.text

m = re.search(r'"collectionToken":"([A-Za-z0-9_/=+]+)"', t)
token = m.group(1) if m else None
lsd = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', t).group(1)
rev = re.search(r'"client_revision":(\d+)', t).group(1)
print("collectionToken:", bool(token), token[:50] if token else "")
print("lsd:", lsd[:20], "rev:", rev)

# doc_id candidates for the feed query from the page's inline scripts
# (FB pages embed "doc_id":"..." for scheduled server calls)
docs = re.findall(r'"doc_id":"(\d{15,22})"', t)
print("doc_ids inline:", len(docs), docs[:8])

def try_query(doc_id, name):
    form = {
        "av": "0", "__d": "www", "__user": "0", "__a": "1", "__req": "f",
        "dpr": "1", "__ccg": "EXCELLENT", "__rev": rev, "__s": "x",
        "__comet_req": "7", "lsd": lsd, "jazoest": "22349",
        "__spin_r": rev, "__spin_b": "trunk", "__spin_t": str(int(time.time())),
        "fb_api_caller_class": "RelayModern",
        "fb_api_req_friendly_name": name,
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
                         "x-fb-friendly-name": name,
                         "x-fb-lsd": lsd, "x-csrftoken": lsd},
                data=form, timeout=30)
    body = rr.text
    short = body[:220]
    print(f"[{name} doc {doc_id}]", rr.status_code, short)
    return rr

for doc in (docs[:4] or ["7904187383124428"]):
    try_query(doc, "ProfileCometTimelineFeedQuery")
