"""Probe 30c: two single-post requests — one link post, one video post —
to capture attachment shapes without walking the feed."""
import os, sys, json, base64
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archivr.fb import FbGuest

g = FbGuest()
PAGE = "https://www.facebook.com/pslatlanta/"
g._warm(PAGE)

LINK_POST = "654082706908053"   # text-type post with a real permalink
VIDEO_POST = "1398712065778443" # video post from media dump earlier

def story_id_for(pid):
    # 'Uzpf' prefix + base64('pageid:postid:postid')
    return "Uzpf" + base64.b64encode(
        f"100069189880405:{pid}:{pid}".encode()).decode()

DOC = "28816983304573181"  # CometSinglePostDialogContentQuery (from user's capture)

def fetch(pid):
    sid = story_id_for(pid)
    PV_BASE = {
        "__relay_internal__pv__GHLShouldChangeAdIdFieldNamerelayprovider": False,
        "__relay_internal__pv__GHLShouldChangeSponsoredDataFieldNamerelayprovider": False,
        "__relay_internal__pv__CometFeedStory_enable_reactor_facepilerelayprovider": False,
        "__relay_internal__pv__CometFeedStory_enable_social_bubblesrelayprovider": False,
        "__relay_internal__pv__CometFeedStory_enable_post_permalink_white_space_clickrelayprovider": False,
        "__relay_internal__pv__CometUFICommentActionLinksRewriteEnabledrelayprovider": False,
        "__relay_internal__pv__CometUFICommentAvatarStickerAnimatedImagerelayprovider": False,
        "__relay_internal__pv__IsWorkUserrelayprovider": False,
        "__relay_internal__pv__TestPilotShouldIncludeDemoAdUseCaserelayprovider": False,
        "__relay_internal__pv__FBReels_deprecate_short_form_video_context_gkrelayprovider": False,
        "__relay_internal__pv__FBReels_enable_view_dubbed_audio_type_gkrelayprovider": False,
        "__relay_internal__pv__CometFeedShareMedia_shouldPrefetchShareImagerelayprovider": False,
        "__relay_internal__pv__CometImmersivePhotoCanUserDisable3DMotionrelayprovider": False,
        "__relay_internal__pv__WorkCometIsEmployeeGKProviderrelayprovider": False,
        "__relay_internal__pv__IsMergQAPollsrelayprovider": False,
        "__relay_internal__pv__FBReelsMediaFooter_comet_enable_reels_ads_gkrelayprovider": True,
        "__relay_internal__pv__CometUFIReactionsEnableShortNamerelayprovider": False,
        "__relay_internal__pv__CometUFICommentAutoTranslationTyperelayprovider": "AUTO_TRANSLATE",
        "__relay_internal__pv__CometUFIShareActionMigrationrelayprovider": True,
        "__relay_internal__pv__CometUFISingleLineUFIrelayprovider": False,
        "__relay_internal__pv__relay_provider_comet_ufi_ssr_seo_deferrelayprovider": True,
        "__relay_internal__pv__CometUFI_dedicated_comment_routable_dialog_gkrelayprovider": True,
        "__relay_internal__pv__ReelsIFUCard_reelsIFULikeCountrelayprovider": False,
        "__relay_internal__pv__FBReelsIFUTileContent_reelsIFUPlayOnHoverrelayprovider": False,
        "__relay_internal__pv__GroupsCometGYSJFeedItemHeightrelayprovider": 150,
        "__relay_internal__pv__StoriesShouldEnablePhotosensitiveContentWarningrelayprovider": False,
        "__relay_internal__pv__ShouldEnableBakedInTextStoriesrelayprovider": False,
        "__relay_internal__pv__StoriesShouldIncludeFbNotesrelayprovider": False,
        "__relay_internal__pv__ProfileCometSeoIsViewerLoggedOutrelayprovider": True,
    }
    vars_ = dict(PV_BASE)
    vars_.update({
        "feedbackSource": 2, "feedLocation": "POST_PERMALINK_DIALOG",
        "focusCommentID": None, "privacySelectorRenderLocation": "COMET_STREAM",
        "referringStoryRenderLocation": "timeline", "renderLocation": "permalink",
        "scale": 1, "shouldChangeNodeFieldName": True,
        "storyID": sid, "useDefaultActor": False,
    })
    return g._graphql("CometSinglePostDialogContentQuery", DOC, vars_, PAGE)

def chunks_of(body):
    # reuse the stream parser if exposed
    for name in ("parse_stream", "_parse_stream"):
        fn = getattr(g, name, None) or getattr(FbGuest, name, None)
        if fn: return fn(body)
    return [json.loads(body)]

for label, pid in (("LINK", LINK_POST), ("VIDEO", VIDEO_POST)):
    try:
        body = fetch(pid)
        chunks = chunks_of(body)
        blob = json.dumps(chunks)
        print(f"=== {label} {pid}: {len(body)} bytes, {len(chunks)} chunks")
        if label == "LINK":
            # find styling / title / description / url fields
            hits = []
            def find(o, path=""):
                if isinstance(o, dict):
                    if ("title" in o or "description" in o) and isinstance(
                            (o.get("title") or o.get("description")), str):
                        hits.append((path, {k: o.get(k) for k in
                            ("__typename", "title", "description", "url",
                             "wwwURL", "style_list") if k in o}))
                    for k, v in o.items(): find(v, f"{path}.{k}"[:110])
                elif isinstance(o, list):
                    for i, x in enumerate(o[:2]): find(x, f"{path}[{i}]"[:110])
            for c in chunks:
                if isinstance(c, dict): find(c)
            seen = set()
            for path, d in hits:
                key = json.dumps(d, sort_keys=True)
                if key in seen: continue
                seen.add(key)
                print(" ", path[:110], "->", json.dumps(d)[:400])
        else:
            # thumbnail shapes
            def find(o, path=""):
                if isinstance(o, dict):
                    if "preferred_thumbnail" in o:
                        pt = o["preferred_thumbnail"]
                        uri = ((pt.get("image") or {}).get("uri")) if isinstance(pt, dict) else None
                        print("  THUMB", path[:110], "->", str(uri)[:90])
                    for k, v in o.items(): find(v, f"{path}.{k}"[:110])
                elif isinstance(o, list):
                    for i, x in enumerate(o[:2]): find(x, f"{path}[{i}]"[:110])
            for c in chunks:
                if isinstance(c, dict): find(c)
    except Exception as e:
        print(f"=== {label} {pid} FAILED: {type(e).__name__}: {e}")
