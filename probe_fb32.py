"""Probe 32: on fresh IP, walk the feed hunting for
(a) link-attachment stories (no message, no media) -> dump attachment JSON
(b) single-video stories -> find the preferred_thumbnail path"""
import os, sys, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest

g = FbGuest()
PAGE = "https://www.facebook.com/pslatlanta/"
g._warm(PAGE)

link_captured = None
video_captured = None
n = 0
for stories, _next in g.feed_pages(PAGE, "100069189880405", max_pages=25):
    n += 1
    for st in stories:
        content = ((st.get("comet_sections") or {}).get("content") or {}).get("story") or {}
        rich = content or st
        message = ((rich.get("message") or {}) or {}).get("text") or ""
        atts = content.get("attachments") or st.get("attachments") or []
        media = FbGuest.story_media(st)

        if link_captured is None and not message and not media and atts:
            link_captured = atts
            print(f"[page {n}] LINK story captured — post_id={st.get('post_id')}")

        if video_captured is None and any(k == "video" for k, _, _ in media):
            def find_thumb(o, path=""):
                if isinstance(o, dict):
                    for k in ("preferred_thumbnail", "thumbnailImage", "thumbnail_image"):
                        v = o.get(k)
                        if isinstance(v, dict):
                            uri = (v.get("image") or {}).get("uri") or v.get("uri")
                            if isinstance(uri, str) and uri.startswith("http"):
                                print(f"[page {n}] THUMB {path}.{k} -> {uri[:100]}")
                                return True
                    for k, v in o.items():
                        if find_thumb(v, f"{path}.{k}"[:100]):
                            return True
                elif isinstance(o, list):
                    for i, x in enumerate(o[:3]):
                        if find_thumb(x, f"{path}[{i}]"[:100]):
                            return True
                return False
            if find_thumb(content.get("attachments") or {}):
                video_captured = True
    if link_captured and video_captured:
        break

print(f"\nscanned {n} pages; link={link_captured is not None} video_thumb={video_captured is not None}")
if link_captured:
    print("=== LINK attachment JSON ===")
    print(json.dumps(link_captured, indent=1)[:4000])
